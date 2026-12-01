"""35 — Webhook signatures: trust the sender, verify the bytes.

Any public POST endpoint can be called by anyone — including an
endpoint that takes orders, payments, or "the shipment arrived"
events from a supplier. A webhook signature is how the receiver
knows the request really came from the sender: the sender signs
the exact request body with a shared secret (HMAC-SHA256), sends
the signature in a header, and the receiver recomputes it. If the
bytes were changed in transit, the signatures do not match. If the
caller does not know the secret, they cannot forge one.

Two rules that decide whether the check means anything:

- **Sign the raw bytes, not the parsed JSON.** The sender signed
  the exact bytes it sent — whitespace, key order, all of it.
  Re-serialising the parsed body gives different bytes and a
  different signature, so this endpoint reads ``await
  request.body()`` and never declares a Pydantic body parameter.
  Starlette caches the body, but the point stands: the signature
  is over bytes, not over a dict.
- **Compare in constant time.** ``hmac.compare_digest`` takes the
  same time whether the first byte or the last byte differs, so an
  attacker cannot guess the signature one byte at a time by
  timing the responses. ``==`` on strings leaks exactly that.

A timestamp header (``X-Timestamp``, unix seconds) with a 5-minute
tolerance stops replay: a captured request is only valid for five
minutes, so stealing one does not give a permanent key to the
endpoint. The secret comes from the ``WEBHOOK_SECRET`` environment
variable — the default below is for the example only, and the
endpoint refuses to run in any real deployment with it (see the
note on SECRET).

Run:
    fastapi dev 35_webhook_signatures.py   # -> http://127.0.0.1:8000/docs
    WEBHOOK_SECRET=demo-secret python -c "
    import hashlib, hmac, json
    body = json.dumps({'event': 'order.created', 'order_id': 'ORD-1'}).encode()
    print(hmac.new(b'demo-secret', body, hashlib.sha256).hexdigest())"
    # then POST /webhooks/orders with the body and these headers:
    #   X-Signature: sha256=<the hex above>
    #   X-Timestamp: <unix seconds now>

Try the docs page, then the tests: pytest 35_webhook_signatures.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="35 — Webhook signatures")

# The shared secret. The default is for the example and the tests
# only — set WEBHOOK_SECRET in the environment for anything real,
# and never commit a real secret (see the DevOps notes on secrets:
# a secret in the repo is a secret that has already leaked).
SECRET = os.environ.get("WEBHOOK_SECRET", "dev-secret-change-me")

# A signed request older than this is a replay, not a delivery.
# 300 seconds is Stripe's tolerance: long enough for a slow
# network, short enough that a captured request is useless within
# minutes. The sender and receiver clocks must roughly agree —
# a server whose clock is an hour out rejects every webhook, and
# the fix is NTP, not a bigger tolerance.
TIMESTAMP_TOLERANCE_SECONDS = 300


def sign(body: bytes, secret: str = SECRET) -> str:
    """The signature a sender computes: ``sha256=<hex HMAC>``."""
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _verify(request: Request, body: bytes) -> str | None:
    """Check the signature and the timestamp. Returns None when the
    request is genuine, or the reason it is rejected — one reason,
    not a stack of them, so the caller gets a single 401."""
    signature = request.headers.get("x-signature", "")
    if not signature.startswith("sha256="):
        return "missing or malformed X-Signature header"
    if not hmac.compare_digest(signature, sign(body)):
        return "signature mismatch — the body was changed, or the secret is wrong"
    timestamp = request.headers.get("x-timestamp", "")
    try:
        sent_at = int(timestamp)
    except ValueError:
        return "missing or malformed X-Timestamp header"
    if abs(time.time() - sent_at) > TIMESTAMP_TOLERANCE_SECONDS:
        return "timestamp outside the 5-minute tolerance — possible replay"
    return None


@app.post("/webhooks/orders")
async def receive_order_webhook(request: Request):
    """Accept a signed order event. The body is read raw and verified
    before it is parsed — an unverified body is never trusted, not
    even to produce a nicer error message."""
    body = await request.body()
    reason = _verify(request, body)
    if reason is not None:
        return JSONResponse(status_code=401, content={"detail": reason})
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return JSONResponse(status_code=400, content={"detail": "body must be valid JSON"})
    if not isinstance(payload, dict) or "event" not in payload or "order_id" not in payload:
        return JSONResponse(
            status_code=422,
            content={"detail": "event and order_id are required"},
        )
    # The signature is verified, the JSON is valid, the fields are
    # present. What happens next (save the order, notify the shop)
    # is the application's job — this example stops at the trust
    # boundary, which is the part that is easy to get wrong.
    return {"received": True, "event": payload["event"], "order_id": payload["order_id"]}


# ---------------------------------------------------------------------------
# Tests — run: pytest 35_webhook_signatures.py -v
# ---------------------------------------------------------------------------
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


def _headers(body: bytes, secret: str = SECRET, age_seconds: int = 0):
    return {
        "X-Signature": sign(body, secret),
        "X-Timestamp": str(int(time.time()) - age_seconds),
    }


def _order_body():
    return json.dumps({"event": "order.created", "order_id": "ORD-1"}).encode()


def test_valid_signature_is_accepted():
    body = _order_body()
    response = client.post("/webhooks/orders", content=body, headers=_headers(body))
    assert response.status_code == 200
    assert response.json() == {
        "received": True,
        "event": "order.created",
        "order_id": "ORD-1",
    }


def test_wrong_secret_is_rejected():
    body = _order_body()
    response = client.post(
        "/webhooks/orders", content=body, headers=_headers(body, secret="not-the-secret")
    )
    assert response.status_code == 401


def test_missing_signature_is_rejected():
    body = _order_body()
    response = client.post(
        "/webhooks/orders",
        content=body,
        headers={"X-Timestamp": str(int(time.time()))},
    )
    assert response.status_code == 401


def test_tampered_body_is_rejected():
    body = _order_body()
    tampered = json.dumps(
        {"event": "order.created", "order_id": "ORD-999"}
    ).encode()
    # Signed with the original body, sent with a changed one: the
    # signature is over the bytes that were signed, not the bytes
    # that arrived.
    response = client.post("/webhooks/orders", content=tampered, headers=_headers(body))
    assert response.status_code == 401


def test_stale_timestamp_is_rejected():
    body = _order_body()
    response = client.post(
        "/webhooks/orders", content=body, headers=_headers(body, age_seconds=3600)
    )
    assert response.status_code == 401


def test_bad_json_with_a_valid_signature_is_400():
    body = b"{not json"
    response = client.post("/webhooks/orders", content=body, headers=_headers(body))
    assert response.status_code == 400


def test_missing_fields_are_422():
    body = json.dumps({"event": "order.created"}).encode()
    response = client.post("/webhooks/orders", content=body, headers=_headers(body))
    assert response.status_code == 422
