"""40 — Idempotency keys: make a retried POST safe to send twice.

A client that POSTs "charge this customer $50" and gets no answer
back has a nasty choice: retry and risk charging twice, or give up
and risk charging never. Networks drop responses all the time — a
timeout on the client side does not mean the server never ran the
request — so "just retry" is the normal, correct instinct, and the
server has to make that instinct safe. An idempotency key does
exactly that: the client generates one unique key per logical
operation (a UUID is the usual choice), sends it in an
``Idempotency-Key`` header, and the server remembers the response
it sent for that key. A retry with the same key and the same body
gets the *stored* response back — same order id, same 201 — and
no second order is ever created. The retry becomes free.

(a) **The key identifies the operation, not the request.**
Two different orders must use two different keys, even if the
bodies happen to be identical — the key is what makes them two
operations. That is why the client, not the server, generates
the key: only the client knows whether this POST is a retry of
the one that timed out or a genuinely new order. A server that
invented the key could never tell those apart. Keys are scoped
per endpoint here (one store for ``/orders``); a real service
scopes them per user or per API key too, so one customer's key
can never replay another customer's order.

(b) **The payload fingerprint catches key reuse.**
A key reused with a *different* body is a client bug — the
client recycled a key it should have retired — and silently
replaying the old response would hide it. So the server stores
a fingerprint of the request body (SHA-256 of the canonical
JSON, the same trick 39 uses for ETags) alongside the stored
response. Same key + same fingerprint: replay. Same key +
different fingerprint: 409 Conflict, and nothing is created.
The 409 is the honest answer: "this key already means
something else, pick a new key". The fingerprint comparison is
what turns "the key exists" from a guess into a check.

(c) **Replayed vs fresh, and how the client can tell.**
A replayed response carries ``Idempotency-Replayed: true``; a
fresh creation carries ``false``. The body and status are
identical either way — the client code that handles the
response does not need a special case — but the header lets
logs, metrics, and a curious developer see that a retry
happened. The ``Idempotency-Key`` itself is echoed back too,
so a client that logs response headers can match a response
to the key it sent without keeping its own map.

(d) **Keys expire, and the store is the honest limitation.**
A key is kept for ``IDEMPOTENCY_TTL_SECONDS`` (24 hours here):
long enough to cover any realistic retry window — a client
does not retry a payment three days later and expect the same
answer — and short enough that the store does not grow
forever. Expired entries are pruned lazily on each POST, and
an expired key is treated as brand new: a retry after expiry
creates a new order, which is the correct behaviour once the
server has forgotten the first one. The in-memory dict is the
whole store here, and that is the one thing you must *not*
copy into production as-is: two server processes (or a
restart) would each have their own dict, and a retry landing
on the other process would double-charge. Production stores
the key, fingerprint, and response in a shared store — a
database row or Redis key, written atomically with the order
itself — so every worker sees the same answer. The logic in
this file is the same either way; only the dict changes.

Run:
    fastapi dev 40_idempotency_keys.py   # -> http://127.0.0.1:8000/docs

Try:
    curl -i -X POST -H 'Content-Type: application/json' \\
         -H 'Idempotency-Key: 550e8400-e29b-41d4-a716-446655440000' \\
         -d '{"item": "Ceramic Vase", "quantity": 2, "price_cents": 4500}' \\
         http://127.0.0.1:8000/orders
         -> 201, total_cents 9000, Idempotency-Replayed: false
    curl -i -X POST -H 'Content-Type: application/json' \\
         -H 'Idempotency-Key: 550e8400-e29b-41d4-a716-446655440000' \\
         -d '{"item": "Ceramic Vase", "quantity": 2, "price_cents": 4500}' \\
         http://127.0.0.1:8000/orders
         -> 201 again, SAME order id, Idempotency-Replayed: true
    curl -i -X POST -H 'Content-Type: application/json' \\
         -H 'Idempotency-Key: 550e8400-e29b-41d4-a716-446655440000' \\
         -d '{"item": "Ceramic Vase", "quantity": 3, "price_cents": 4500}' \\
         http://127.0.0.1:8000/orders
         -> 409 Conflict, key reused with a different payload
    curl -i -X POST -H 'Content-Type: application/json' \\
         -d '{"item": "Ceramic Vase", "quantity": 1, "price_cents": 4500}' \\
         http://127.0.0.1:8000/orders
         -> 400, Idempotency-Key header is required
    GET  /orders      -> every order created so far
    GET  /orders/1   -> one order, or 404

Try the docs page, then the tests: pytest 40_idempotency_keys.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import hashlib
import json
import time

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

app = FastAPI(title="40 — Idempotency keys for safe POST retries")

# How long a key (and its stored response) is remembered: 24 hours.
# Long enough for any realistic retry window, short enough that the
# store does not grow without bound. A retry after expiry is
# treated as a brand-new request — the server has forgotten the
# first one, so replaying it is no longer possible.
IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60

# In-memory stores, guide-example style. ORDERS is the business
# data; IDEMPOTENCY maps a key to the response that key already
# produced, plus the fingerprint of the body that produced it.
ORDERS: dict[int, dict] = {}
NEXT_ID = 1
IDEMPOTENCY: dict[str, dict] = {}


class OrderCreate(BaseModel):
    item: str = Field(min_length=1)
    quantity: int = Field(ge=1)
    price_cents: int = Field(ge=0)


def _canonical_json(value: object) -> str:
    """One deterministic rendering of a value: sorted keys, no
    spaces. The fingerprint is a hash of this string, so the same
    body always produces the same fingerprint — and a different
    body (even one that only differs in key order) never does."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _fingerprint(body: dict) -> str:
    """SHA-256 of the canonical body JSON. Stored with the key so
    a later request with the same key but a different body can be
    recognised as a conflict instead of silently replayed."""
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def _prune_expired() -> None:
    """Drop keys past their TTL. Lazy pruning — called on each
    POST — keeps the store bounded without a background job.
    Deleting while iterating would raise, so collect first."""
    now = time.monotonic()
    expired = [
        key
        for key, record in IDEMPOTENCY.items()
        if now - record["created_at"] > IDEMPOTENCY_TTL_SECONDS
    ]
    for key in expired:
        del IDEMPOTENCY[key]


@app.post("/orders", status_code=201)
async def create_order(
    body: OrderCreate,
    idempotency_key: str | None = Header(default=None),
):
    """Create an order — or replay the one this key already made.

    No key: 400, because a POST this endpoint cannot safely
    retry without one. Same key + same body: the stored 201,
    with ``Idempotency-Replayed: true`` and no new order.
    Same key + different body: 409, the key already means
    something else. Otherwise the order is created, the
    response is stored under the key, and the key is echoed
    back in the response headers.
    """
    if idempotency_key is None:
        return JSONResponse(
            status_code=400,
            content={"error": "Idempotency-Key header is required"},
        )
    _prune_expired()

    fingerprint = _fingerprint(body.model_dump())
    record = IDEMPOTENCY.get(idempotency_key)
    if record is not None:
        if record["fingerprint"] != fingerprint:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "idempotency key reused with a different payload"
                },
            )
        # Replay: the exact response the first request got, so
        # the retrying client cannot tell (and does not need to)
        # that this is the second time.
        return JSONResponse(
            status_code=record["status_code"],
            content=record["body"],
            headers={
                "Idempotency-Key": idempotency_key,
                "Idempotency-Replayed": "true",
            },
        )

    global NEXT_ID
    order = {
        "id": NEXT_ID,
        "item": body.item,
        "quantity": body.quantity,
        "price_cents": body.price_cents,
        # The server computes the total; the client never sends
        # it, so a tampered total cannot slip through.
        "total_cents": body.quantity * body.price_cents,
    }
    ORDERS[NEXT_ID] = order
    NEXT_ID += 1
    IDEMPOTENCY[idempotency_key] = {
        "fingerprint": fingerprint,
        "status_code": 201,
        "body": order,
        "created_at": time.monotonic(),
    }
    return JSONResponse(
        status_code=201,
        content=order,
        headers={
            "Idempotency-Key": idempotency_key,
            "Idempotency-Replayed": "false",
        },
    )


@app.get("/orders")
async def list_orders():
    """Every order created so far, in creation order. Replays
    never add to this list — that is the point of the key."""
    return {"orders": [ORDERS[order_id] for order_id in sorted(ORDERS)]}


@app.get("/orders/{order_id}")
async def get_order(order_id: int):
    """One order, or a 404. Reads are naturally idempotent —
    they change nothing — so they need no key at all."""
    order = ORDERS.get(order_id)
    if order is None:
        return JSONResponse(status_code=404, content={"error": "order not found"})
    return order


# ---------------------------------------------------------------------------
# Tests — run: pytest 40_idempotency_keys.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)

KEY = "550e8400-e29b-41d4-a716-446655440000"
OTHER_KEY = "6ba7b810-9dad-11d1-80b4-00c04fd430c8"
BODY = {"item": "Ceramic Vase", "quantity": 2, "price_cents": 4500}


@pytest.fixture(autouse=True)
def _reset_store():
    """Each test starts with no orders and no keys, so a replay
    in one test cannot change another test's order ids."""
    global NEXT_ID
    ORDERS.clear()
    IDEMPOTENCY.clear()
    NEXT_ID = 1
    yield


def test_create_order_returns_201_with_server_computed_total():
    response = client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    assert response.status_code == 201
    assert response.json() == {
        "id": 1,
        "item": "Ceramic Vase",
        "quantity": 2,
        "price_cents": 4500,
        "total_cents": 9000,  # 2 x 4500, computed server-side
    }
    # The key is echoed back, and this was a fresh creation.
    assert response.headers["idempotency-key"] == KEY
    assert response.headers["idempotency-replayed"] == "false"


def test_missing_idempotency_key_returns_400():
    response = client.post("/orders", json=BODY)
    assert response.status_code == 400
    assert response.json() == {"error": "Idempotency-Key header is required"}
    assert client.get("/orders").json()["orders"] == []


def test_replay_same_key_same_body_returns_same_order():
    first = client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    assert first.status_code == 201
    replay = client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    assert replay.status_code == 201
    # Same order id, same body — the client cannot tell this is
    # the second time, which is exactly what a retry wants.
    assert replay.json() == first.json()
    assert replay.json()["id"] == 1
    assert replay.headers["idempotency-replayed"] == "true"
    # And no second order was created.
    assert len(client.get("/orders").json()["orders"]) == 1


def test_same_key_different_body_returns_409():
    created = client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    assert created.status_code == 201
    conflict = client.post(
        "/orders",
        json={"item": "Ceramic Vase", "quantity": 3, "price_cents": 4500},
        headers={"Idempotency-Key": KEY},
    )
    assert conflict.status_code == 409
    assert conflict.json() == {
        "error": "idempotency key reused with a different payload"
    }
    # The conflict created nothing.
    assert len(client.get("/orders").json()["orders"]) == 1
    assert client.get("/orders/1").json()["quantity"] == 2


def test_different_key_same_body_creates_new_order():
    first = client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    second = client.post(
        "/orders", json=BODY, headers={"Idempotency-Key": OTHER_KEY}
    )
    assert first.json()["id"] == 1
    # Same body, different key: a different operation, so a
    # different order. The key is what makes them distinct.
    assert second.status_code == 201
    assert second.json()["id"] == 2
    assert second.headers["idempotency-replayed"] == "false"
    assert len(client.get("/orders").json()["orders"]) == 2


def test_replay_does_not_consume_next_id():
    client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})  # replay
    second = client.post("/orders", json=BODY, headers={"Idempotency-Key": OTHER_KEY})
    # The replay created nothing, so the next real order is id 2,
    # not 3 — ids only move when an order is really created.
    assert second.json()["id"] == 2


def test_get_order_and_404():
    client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    found = client.get("/orders/1")
    assert found.status_code == 200
    assert found.json()["item"] == "Ceramic Vase"
    missing = client.get("/orders/99")
    assert missing.status_code == 404
    assert missing.json() == {"error": "order not found"}


def test_list_orders_returns_creation_order():
    client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    client.post(
        "/orders",
        json={"item": "Stoneware Mug", "quantity": 1, "price_cents": 2400},
        headers={"Idempotency-Key": OTHER_KEY},
    )
    orders = client.get("/orders").json()["orders"]
    assert [order["id"] for order in orders] == [1, 2]
    assert [order["item"] for order in orders] == [
        "Ceramic Vase",
        "Stoneware Mug",
    ]


def test_validation_rejects_bad_body():
    # quantity 0 and a negative price are both rejected by the
    # Pydantic model before any key is stored — a rejected
    # request must not consume the key.
    bad_quantity = client.post(
        "/orders",
        json={"item": "Vase", "quantity": 0, "price_cents": 100},
        headers={"Idempotency-Key": KEY},
    )
    assert bad_quantity.status_code == 422
    bad_price = client.post(
        "/orders",
        json={"item": "Vase", "quantity": 1, "price_cents": -5},
        headers={"Idempotency-Key": KEY},
    )
    assert bad_price.status_code == 422
    # The key is still unused: a valid body with it creates id 1.
    created = client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    assert created.status_code == 201
    assert created.json()["id"] == 1


def test_expired_key_is_treated_as_new():
    first = client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    assert first.status_code == 201
    # Age the stored record past the TTL, as if a day had passed.
    IDEMPOTENCY[KEY]["created_at"] = (
        time.monotonic() - IDEMPOTENCY_TTL_SECONDS - 1
    )
    retry = client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    # The server has forgotten the first request, so this is a
    # fresh creation — a new order, not a replay.
    assert retry.status_code == 201
    assert retry.json()["id"] == 2
    assert retry.headers["idempotency-replayed"] == "false"


def test_expired_key_with_different_body_is_not_a_conflict():
    client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    IDEMPOTENCY[KEY]["created_at"] = (
        time.monotonic() - IDEMPOTENCY_TTL_SECONDS - 1
    )
    # The old fingerprint expired with the key, so a different
    # body under the same key is a new operation, not a 409.
    retry = client.post(
        "/orders",
        json={"item": "Ceramic Vase", "quantity": 3, "price_cents": 4500},
        headers={"Idempotency-Key": KEY},
    )
    assert retry.status_code == 201
    assert retry.json()["id"] == 2
    assert retry.json()["quantity"] == 3


def test_replayed_body_is_identical_to_original():
    first = client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    replay = client.post("/orders", json=BODY, headers={"Idempotency-Key": KEY})
    # Byte-for-byte the same JSON, not just the same fields: a
    # client that cached the first response can use either.
    assert replay.content == first.content
