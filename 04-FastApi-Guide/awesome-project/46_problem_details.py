"""46 — RFC 7807 problem-details error responses.

FastAPI's default error body is ``{"detail": ...}`` — fine for a
demo, awkward for a client. Every endpoint invents its own shape,
the client cannot tell a validation failure from a missing item
without string-matching prose, and a 500 either leaks a stack
trace or says nothing useful at all. RFC 7807 (updated by RFC
9457) fixes that with one standard shape for every error, sent as
``application/problem+json``. This module puts *every* error —
raised, validation, routing, and unexpected — through that one
shape, and proves each case with a test.

(a) **The five core members.** ``type`` is a URI identifying the
*kind* of problem (``https://example.com/problems/item-not-found``)
— it is the stable, machine-readable code a client branches on,
and it should resolve to human documentation; ``about:blank``
means "no specific type, just the status". ``title`` is a short,
stable summary of that type ("Item not found") — it must not
change between occurrences, so clients may display it but should
never parse it. ``status`` repeats the HTTP status code in the
body, so a logged or forwarded body still says what happened.
``detail`` is the human explanation of *this* occurrence ("Item
99 does not exist") — free to vary, written for the person
reading the response, never parsed by code. ``instance`` is a URI
for this specific occurrence; here it is the request path, which
is exactly what you paste into a bug report. The media type is
half the contract: ``application/problem+json`` tells the client
"parse this as a problem" before it reads a single field.

(b) **Extension members carry the machine-readable extras.** The
RFC explicitly allows extra members, and that is where the real
value is: a validation problem carries ``errors`` (one entry per
bad field: ``field``, ``message``, ``code``), an out-of-stock
problem carries ``available`` and ``requested`` as numbers, a 500
carries a ``trace_id`` the user can quote to support. Extensions
must never reuse a core name (``type``/``title``/``status``/
``detail``/``instance``) — the helper below refuses, because a
client that trusts ``status`` must never find it overwritten by
an extension. Document your extensions next to the ``type`` URI;
an undocumented extension is just another ad-hoc shape.

(c) **Three handlers, one shape.** (1) A domain exception
(``Problem``) raised by endpoints for expected failures — 404,
409 — carrying its type/title/detail/extensions. (2)
``RequestValidationError``: FastAPI's 422 list is mapped into
the ``errors`` extension, dropping Pydantic's ``input`` and
``ctx`` — echoing the submitted value back can leak a password
or token the client just sent, and ``ctx`` can hold internal
objects. Keep ``loc`` (as a dotted ``field``), ``msg`` and the
error ``type`` as ``code``; that is all a form needs to mark the
bad fields. (3) ``StarletteHTTPException`` for framework errors
(unknown route 404, wrong method 405) and a catch-all
``Exception`` handler for the unexpected. Headers still matter:
the 405 keeps its ``Allow`` header and a 429 would keep
``Retry-After`` — problem+json replaces the *body*, not HTTP.

(d) **When NOT to leak internals.** The 500 handler is the
important one. It logs the real exception server-side, then
returns a fixed title/detail plus a ``trace_id`` — never
``str(exc)``, never a traceback, never a SQL statement, file
path, host name or connection string. Those help an attacker map
your stack and help the user not at all; the ``trace_id`` is the
bridge between "it broke for me" and the log line that says why.
The same rule applies, more quietly, to 4xx: "Item 99 does not
exist" is fine, but do not confirm that item 99 exists for a
*different* user — for resources the caller may not see, a plain
404 problem beats a detailed 403. Detail is for the caller's own
mistakes; silence is for everyone else's data.

Run:
    fastapi dev 46_problem_details.py   # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /46/,
    # /46/items/1, /46/items/99, /46/orders, /46/boom, /46/problems.

Try:
    curl -i http://127.0.0.1:8000/items/99
         -> 404 application/problem+json
            {"type": "https://example.com/problems/item-not-found",
             "title": "Item not found", "status": 404,
             "detail": "Item 99 does not exist.",
             "instance": "/items/99", "item_id": 99}
    curl -i -X POST http://127.0.0.1:8000/orders \\
         -H 'Content-Type: application/json' \\
         -d '{"item_id": 1, "quantity": 50}'
         -> 409 problem+json, extension members
            "available": 3, "requested": 50
    curl -i -X POST http://127.0.0.1:8000/orders \\
         -H 'Content-Type: application/json' \\
         -d '{"item_id": "x", "quantity": 0}'
         -> 422 problem+json, "errors": [{"field": "body.quantity",
            "message": "Input should be greater than 0",
            "code": "greater_than"}, ...] — no echoed input
    curl -i http://127.0.0.1:8000/boom
         -> 500 problem+json, generic detail + "trace_id";
            the real error is in the server log only
    curl -i http://127.0.0.1:8000/nope
         -> 404 problem+json, type about:blank (framework error)
    curl http://127.0.0.1:8000/problems
         -> 200, the catalogue of problem types this API can send

Try the docs page, then the tests: pytest 46_problem_details.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import logging
import uuid
from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)

app = FastAPI(title="46 — RFC 7807 problem details")

# Problem type URIs: stable identifiers a client branches on.
# In a real API each one resolves to documentation for that
# problem (what it means, what to do, which extensions it has).
PROBLEM_BASE = "https://example.com/problems"
TYPE_ITEM_NOT_FOUND = f"{PROBLEM_BASE}/item-not-found"
TYPE_INSUFFICIENT_STOCK = f"{PROBLEM_BASE}/insufficient-stock"
TYPE_VALIDATION = f"{PROBLEM_BASE}/validation-failed"
TYPE_INTERNAL = f"{PROBLEM_BASE}/internal-error"
# "about:blank" is the RFC's value for "no specific type — the
# status code is the whole story" (framework 404/405 here).
TYPE_ABOUT_BLANK = "about:blank"

CORE_MEMBERS = {"type", "title", "status", "detail", "instance"}


def problem_response(
    request: Request,
    *,
    status: int,
    title: str,
    detail: str,
    type_uri: str = TYPE_ABOUT_BLANK,
    headers: dict | None = None,
    **extensions,
) -> JSONResponse:
    """Build one RFC 7807 body. Every error in this app goes
    through here, so the shape can never drift between endpoints.
    `instance` is the request path (under the hub that includes
    the /46 prefix — exactly the URL the client called)."""
    clash = CORE_MEMBERS & extensions.keys()
    if clash:
        # An extension must never overwrite a core member: a
        # client that trusts `status` would silently break.
        raise ValueError(f"extension members clash with core: {sorted(clash)}")
    body = {
        "type": type_uri,
        "title": title,
        "status": status,
        "detail": detail,
        # request.url.path, not the route template: the instance
        # identifies this occurrence, so /items/99, not /items/{id}.
        "instance": request.url.path,
        **extensions,
    }
    return JSONResponse(
        status_code=status,
        content=body,
        # The media type is half the contract: it tells the
        # client "parse this as a problem" up front.
        media_type="application/problem+json",
        headers=headers,
    )


class Problem(Exception):
    """An expected, domain-level failure an endpoint raises on
    purpose (404, 409, ...). Carries everything the handler
    needs; endpoints never build error bodies by hand."""

    def __init__(
        self,
        *,
        status: int,
        title: str,
        detail: str,
        type_uri: str,
        **extensions,
    ):
        super().__init__(detail)
        self.status = status
        self.title = title
        self.detail = detail
        self.type_uri = type_uri
        self.extensions = extensions


@app.exception_handler(Problem)
async def problem_handler(request: Request, exc: Problem) -> JSONResponse:
    return problem_response(
        request,
        status=exc.status,
        title=exc.title,
        detail=exc.detail,
        type_uri=exc.type_uri,
        **exc.extensions,
    )


@app.exception_handler(RequestValidationError)
async def validation_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Map FastAPI's 422 list into the `errors` extension member.
    Keep field/message/code only: Pydantic's `input` echoes the
    submitted value back (a password field would round-trip) and
    `ctx` can hold internal objects — neither belongs in a body."""
    errors = [
        {
            "field": ".".join(str(part) for part in err["loc"]),
            "message": err["msg"],
            "code": err["type"],
        }
        for err in exc.errors()
    ]
    return problem_response(
        request,
        status=422,
        title="Validation failed",
        detail="One or more fields are invalid; see errors.",
        type_uri=TYPE_VALIDATION,
        errors=errors,
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """Framework errors (unknown route, wrong method) get the
    same shape with type about:blank. Headers are preserved —
    a 405 without `Allow` (or a 429 without `Retry-After`) would
    be a worse response, problem+json or not."""
    title = HTTPStatus(exc.status_code).phrase
    detail = exc.detail if isinstance(exc.detail, str) else title
    return problem_response(
        request,
        status=exc.status_code,
        title=title,
        detail=detail,
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(Exception)
async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
    """The catch-all: log everything, reveal nothing. The body
    is fixed text plus a trace_id the user can quote; str(exc),
    tracebacks, SQL, paths and host names stay in the log."""
    trace_id = uuid.uuid4().hex
    logger.exception("unhandled error trace_id=%s path=%s", trace_id, request.url.path)
    return problem_response(
        request,
        status=500,
        title="Internal server error",
        detail="Something went wrong on our side. Quote the trace_id when reporting it.",
        type_uri=TYPE_INTERNAL,
        trace_id=trace_id,
    )


# A tiny in-memory catalogue so the examples have something real
# to find, miss, and run out of.
ITEMS = {
    1: {"id": 1, "name": "Desk lamp", "stock": 3},
    2: {"id": 2, "name": "Notebook", "stock": 25},
}


class Order(BaseModel):
    item_id: int
    quantity: int = Field(gt=0)


@app.get("/")
async def index():
    """A plain index; only errors are problem+json, successes
    stay ordinary JSON — the media type is the signal."""
    return {
        "message": "RFC 7807 problem-details demo",
        "endpoints": ["/items/1", "/items/99", "/orders", "/boom", "/problems"],
    }


@app.get("/items/{item_id}")
async def get_item(item_id: int):
    """Found: 200. Missing: raise Problem — the handler builds
    the body, including the item_id extension member."""
    item = ITEMS.get(item_id)
    if item is None:
        raise Problem(
            status=404,
            title="Item not found",
            detail=f"Item {item_id} does not exist.",
            type_uri=TYPE_ITEM_NOT_FOUND,
            item_id=item_id,
        )
    return item


@app.post("/orders", status_code=201)
async def create_order(order: Order):
    """Validation (422) happens before this runs; the business
    rule — enough stock — is a 409 problem whose extension
    members carry the numbers a client needs to react."""
    item = ITEMS.get(order.item_id)
    if item is None:
        raise Problem(
            status=404,
            title="Item not found",
            detail=f"Item {order.item_id} does not exist.",
            type_uri=TYPE_ITEM_NOT_FOUND,
            item_id=order.item_id,
        )
    if order.quantity > item["stock"]:
        raise Problem(
            status=409,
            title="Insufficient stock",
            detail=(
                f"Only {item['stock']} of item {order.item_id} in stock; "
                f"{order.quantity} requested."
            ),
            type_uri=TYPE_INSUFFICIENT_STOCK,
            item_id=order.item_id,
            available=item["stock"],
            requested=order.quantity,
        )
    return {"item_id": order.item_id, "quantity": order.quantity, "status": "created"}


@app.get("/boom")
async def boom():
    """An unexpected failure with a sensitive message. The 500
    handler must return none of this text — the test checks."""
    raise RuntimeError(
        "connect to db.internal:5432 failed: password authentication "
        "failed for user 'app_admin' (see /srv/app/config.py:42)"
    )


@app.get("/problems")
async def problems():
    """The catalogue of problem types this API can send, with
    their extension members — in production each type URI
    resolves to a page like this."""
    return {
        "media_type": "application/problem+json",
        "core_members": sorted(CORE_MEMBERS),
        "types": [
            {"type": TYPE_ITEM_NOT_FOUND, "status": 404, "extensions": ["item_id"]},
            {
                "type": TYPE_INSUFFICIENT_STOCK,
                "status": 409,
                "extensions": ["item_id", "available", "requested"],
            },
            {"type": TYPE_VALIDATION, "status": 422, "extensions": ["errors"]},
            {"type": TYPE_INTERNAL, "status": 500, "extensions": ["trace_id"]},
            {"type": TYPE_ABOUT_BLANK, "status": "framework 404/405", "extensions": []},
        ],
    }


# ---------------------------------------------------------------------------
# Tests — run: pytest 46_problem_details.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

# raise_server_exceptions=False so the 500 handler's response is
# asserted, not the exception re-raised into the test.
client = TestClient(app, raise_server_exceptions=False)


def assert_problem(response, status):
    """Every error, whatever raised it: problem+json media type,
    the five core members, and status agreeing with the wire."""
    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert CORE_MEMBERS <= body.keys()
    assert body["status"] == status
    return body


def test_success_is_plain_json_not_problem():
    response = client.get("/items/1")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {"id": 1, "name": "Desk lamp", "stock": 3}


def test_item_not_found_is_a_full_problem():
    body = assert_problem(client.get("/items/99"), 404)
    assert body == {
        "type": TYPE_ITEM_NOT_FOUND,
        "title": "Item not found",
        "status": 404,
        "detail": "Item 99 does not exist.",
        "instance": "/items/99",
        "item_id": 99,
    }


def test_insufficient_stock_carries_extension_numbers():
    body = assert_problem(
        client.post("/orders", json={"item_id": 1, "quantity": 50}), 409
    )
    assert body["type"] == TYPE_INSUFFICIENT_STOCK
    assert body["title"] == "Insufficient stock"
    assert body["instance"] == "/orders"
    # Extensions are numbers a client can act on, not prose.
    assert body["available"] == 3
    assert body["requested"] == 50


def test_order_created_when_stock_allows():
    response = client.post("/orders", json={"item_id": 2, "quantity": 2})
    assert response.status_code == 201
    assert response.json()["status"] == "created"


def test_validation_errors_mapped_without_echoing_input():
    body = assert_problem(
        client.post("/orders", json={"item_id": "x", "quantity": 0}), 422
    )
    assert body["type"] == TYPE_VALIDATION
    assert body["title"] == "Validation failed"
    fields = {err["field"]: err for err in body["errors"]}
    assert fields["body.quantity"]["code"] == "greater_than"
    assert "body.item_id" in fields
    for err in body["errors"]:
        # field/message/code only — never the submitted value.
        assert set(err) == {"field", "message", "code"}


def test_unknown_route_is_about_blank_problem():
    body = assert_problem(client.get("/nope"), 404)
    assert body["type"] == TYPE_ABOUT_BLANK
    assert body["title"] == "Not Found"
    assert body["instance"] == "/nope"


def test_wrong_method_keeps_allow_header():
    # problem+json replaces the body, not HTTP: 405 keeps Allow.
    response = client.delete("/items/1")
    body = assert_problem(response, 405)
    assert body["type"] == TYPE_ABOUT_BLANK
    assert "GET" in response.headers["allow"]


def test_unhandled_error_leaks_nothing_but_trace_id():
    body = assert_problem(client.get("/boom"), 500)
    assert body["type"] == TYPE_INTERNAL
    assert body["title"] == "Internal server error"
    assert body["trace_id"]
    text = str(body)
    for secret in ("db.internal", "app_admin", "config.py", "RuntimeError", "password"):
        assert secret not in text


def test_extension_clashing_with_core_member_is_refused():
    # A fake request is enough: the helper must refuse before it
    # builds a body whose `status` an extension overwrote.
    class FakeURL:
        path = "/x"

    class FakeRequest:
        url = FakeURL()

    with pytest.raises(ValueError, match="clash"):
        problem_response(
            FakeRequest(), status=400, title="t", detail="d", **{"instance": "/evil"}
        )


def test_problems_catalogue_lists_types_and_extensions():
    response = client.get("/problems")
    assert response.status_code == 200
    body = response.json()
    assert body["media_type"] == "application/problem+json"
    types = {entry["type"] for entry in body["types"]}
    assert {TYPE_ITEM_NOT_FOUND, TYPE_VALIDATION, TYPE_INTERNAL} <= types


def test_instance_includes_hub_prefix_when_mounted():
    # Under the hub this app is mounted at /46, so instance must
    # be the URL the client actually called — /46/items/99 — and
    # the handlers must still fire inside the sub-application.
    hub = FastAPI()
    hub.mount("/46", app)
    mounted = TestClient(hub, raise_server_exceptions=False)
    body = assert_problem(mounted.get("/46/items/99"), 404)
    assert body["instance"] == "/46/items/99"
    assert body["type"] == TYPE_ITEM_NOT_FOUND
    boom_body = assert_problem(mounted.get("/46/boom"), 500)
    assert boom_body["instance"] == "/46/boom"
    assert "db.internal" not in str(boom_body)
