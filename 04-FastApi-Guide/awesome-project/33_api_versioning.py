"""33 - API versioning: change the response shape without breaking old clients.

Topic: a public API cannot change its response shape in place — the
moment a client depends on a field, removing or renaming it breaks
that client. Versioning is the answer, and the cheapest versioning
that works is URL versioning: the same router mounted under /v1 and
/v2, with one shared store behind both. The version is in the path,
so it is visible in logs, cacheable by a CDN, and impossible to get
wrong by forgetting a header.

The rule that makes this maintainable: version the representation,
not the data. v1 and v2 read the same in-memory store and the same
product records — only the shape that leaves the server differs.
v1 returns `price` (a bare number, the old shape); v2 returns
`price_aud` plus `currency` and `in_stock` (the shape the shop
actually wants). One store, two serialisers, and the day v1 is
deleted is the day one mount line and one serialiser go away.

v1 is deprecated, not dead: it still answers reads, but every v1
response carries a `Deprecation: true` header and a `Sunset` date,
and v1 writes are gone (POST to /v1 returns 410 Gone, pointing at
/v2). A version that is deprecated without a sunset date is a
version nobody ever removes.

Run:
    fastapi dev 33_api_versioning.py   # -> http://127.0.0.1:8000/docs

Try:
    curl http://127.0.0.1:8000/v1/products        # old shape: price
    curl http://127.0.0.1:8000/v2/products        # new shape: price_aud + currency + in_stock
    curl -i http://127.0.0.1:8000/v1/products/mug-stone   # Deprecation + Sunset headers
    curl -X POST http://127.0.0.1:8000/v1/products -d '{}'   # 410 Gone
    curl -X POST http://127.0.0.1:8000/v2/products \\
      -H 'Content-Type: application/json' \\
      -d '{"id": "mug-blue", "name": "Blue Stoneware Mug", "price_aud": 26, "stock": 5}'
    curl http://127.0.0.1:8000/v3/products        # 404 — no such version

Daily note, 2026-11-30: the version lives in the URL so a client
can never accidentally call the wrong version — and the store stays
single, so a product created through v2 is visible through v1 the
moment it exists.
"""

from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

app = FastAPI(title="33 - API versioning")

# The sunset date for v1 — a real date, not "soon". The shop's
# clients were told when v1 stops answering; the header carries it
# on every v1 response so nobody has to remember the email.
V1_SUNSET = "Sun, 31 May 2027 00:00:00 GMT"

# One store, shared by both versions. In a real app this is the
# database (see 17, SQLModel); here it is an in-memory list so the
# versioning logic is the thing under test, not the query.
STORE: list[dict] = [
    {"id": "mug-stone", "name": "Stoneware Mug", "price_aud": 24, "stock": 18},
    {"id": "bowl-ramen", "name": "Ramen Bowl", "price_aud": 32, "stock": 12},
    {"id": "lamp-rattan", "name": "Rattan Pendant Lamp", "price_aud": 129, "stock": 4},
]


def _find(product_id: str) -> dict | None:
    return next((p for p in STORE if p["id"] == product_id), None)


def _v1_shape(product: dict) -> dict:
    """The old shape: a bare `price`, no currency, no stock flag.

    This is the shape the first clients were built against. It is
    kept exactly as it was — changing v1 to fix its shortcomings
    would break the clients it exists to protect.
    """
    return {
        "id": product["id"],
        "name": product["name"],
        "price": product["price_aud"],
    }


def _v2_shape(product: dict) -> dict:
    """The new shape: explicit currency, and whether it can be bought."""
    return {
        "id": product["id"],
        "name": product["name"],
        "price_aud": product["price_aud"],
        "currency": "AUD",
        "in_stock": product["stock"] > 0,
    }


class ProductCreate(BaseModel):
    """What v2 accepts for a new product. v1 never accepted creates
    through this API — the old clients only ever read — so there is
    no v1 create shape to preserve."""

    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    price_aud: int = Field(ge=0)
    stock: int = Field(ge=0, default=0)


# ---------------------------------------------------------------------------
# v1 — deprecated, read-only. The deprecation headers are added by
# middleware on this sub-app only, so v2 responses never carry them
# and a client can tell which version it is talking to from the
# headers alone.
# ---------------------------------------------------------------------------
v1 = FastAPI(title="33 - API versioning (v1, deprecated)")


@v1.middleware("http")
async def _v1_deprecation_headers(request, call_next):
    response = await call_next(request)
    response.headers["Deprecation"] = "true"
    response.headers["Sunset"] = V1_SUNSET
    return response


@v1.get("/products")
def v1_list_products():
    return [_v1_shape(p) for p in STORE]


@v1.get("/products/{product_id}")
def v1_get_product(product_id: str):
    product = _find(product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="product not found")
    return _v1_shape(product)


@v1.post("/products", status_code=410)
def v1_create_product():
    # Gone, not 404: the route existed and was deliberately removed.
    # The detail says where to go instead — a 410 without a pointer
    # is a dead end, and a dead end is a support ticket.
    return JSONResponse(
        status_code=410,
        content={"detail": "v1 is read-only — create products via POST /v2/products"},
    )


# ---------------------------------------------------------------------------
# v2 — current. Same store, new shape, writes allowed.
# ---------------------------------------------------------------------------
v2 = FastAPI(title="33 - API versioning (v2)")


@v2.get("/products")
def v2_list_products():
    return [_v2_shape(p) for p in STORE]


@v2.get("/products/{product_id}")
def v2_get_product(product_id: str):
    product = _find(product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="product not found")
    return _v2_shape(product)


@v2.post("/products", status_code=201)
def v2_create_product(body: ProductCreate):
    if _find(body.id) is not None:
        raise HTTPException(status_code=409, detail="product id already exists")
    product = body.model_dump()
    STORE.append(product)
    return _v2_shape(product)


# Mount order matters: the version is the first path segment, so a
# request for /v3/products matches neither mount and falls through
# to the main app, which has no such route — a 404, not a guess.
app.mount("/v1", v1)
app.mount("/v2", v2)


@app.get("/health")
def health():
    return JSONResponse({"status": "ok"})


# ---------------------------------------------------------------------------
# Tests (run: uv run pytest 33_api_versioning.py -v)
# ---------------------------------------------------------------------------
from fastapi.testclient import TestClient  # noqa: E402


def _client():
    return TestClient(app)


def test_v1_returns_the_old_shape():
    with _client() as client:
        body = client.get("/v1/products").json()
        assert body[0] == {"id": "mug-stone", "name": "Stoneware Mug", "price": 24}
        assert "price_aud" not in body[0]
        assert "currency" not in body[0]


def test_v2_returns_the_new_shape():
    with _client() as client:
        body = client.get("/v2/products").json()
        assert body[0] == {
            "id": "mug-stone",
            "name": "Stoneware Mug",
            "price_aud": 24,
            "currency": "AUD",
            "in_stock": True,
        }


def test_v1_responses_carry_deprecation_and_sunset():
    with _client() as client:
        response = client.get("/v1/products/mug-stone")
        assert response.headers["Deprecation"] == "true"
        assert response.headers["Sunset"] == V1_SUNSET


def test_v2_responses_carry_no_deprecation_header():
    with _client() as client:
        response = client.get("/v2/products/mug-stone")
        assert "Deprecation" not in response.headers
        assert "Sunset" not in response.headers


def test_v1_create_is_gone_not_missing():
    with _client() as client:
        response = client.post("/v1/products", json={})
        assert response.status_code == 410
        assert "v2" in response.json()["detail"]


def test_v2_create_is_visible_through_v1():
    # The store is shared: a product created in v2 shows up in v1
    # at once, in v1's shape. One store, two serialisers.
    with _client() as client:
        created = client.post(
            "/v2/products",
            json={"id": "mug-blue", "name": "Blue Stoneware Mug", "price_aud": 26, "stock": 5},
        )
        assert created.status_code == 201
        assert created.json()["price_aud"] == 26
        old = client.get("/v1/products/mug-blue").json()
        assert old == {"id": "mug-blue", "name": "Blue Stoneware Mug", "price": 26}
        assert client.post(
            "/v2/products",
            json={"id": "mug-blue", "name": "Blue Stoneware Mug", "price_aud": 26, "stock": 5},
        ).status_code == 409


def test_unknown_version_is_404():
    with _client() as client:
        assert client.get("/v3/products").status_code == 404


def test_missing_product_is_404_in_both_versions():
    with _client() as client:
        assert client.get("/v1/products/nope").status_code == 404
        assert client.get("/v2/products/nope").status_code == 404
