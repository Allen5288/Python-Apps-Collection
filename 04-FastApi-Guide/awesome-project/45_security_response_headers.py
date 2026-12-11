"""45 — Security response headers: HSTS, nosniff, frame options, CSP, and friends.

A browser trusts what your server tells it about its own pages. Six
response headers carry that trust, and they cost nothing to send — one
small middleware sets all of them on every response. The interesting
part is not the list; it is the judgement about *which* responses get
*which* headers, because the same header that protects a page can
break a tool. This module sets a strict default, then exempts exactly
the routes that need it, and proves each case with a test.

(a) **The six headers, and what each one stops.** ``Strict-
Transport-Security`` (HSTS) tells the browser "only ever talk to this
site over HTTPS, for the next year" — it kills SSL-stripping attacks,
where an attacker downgrades the first plain-HTTP request. It only
takes effect over HTTPS: a browser ignores it on a plain-HTTP dev
server, so this module sets it everywhere and the tests assert it is
present, but do not mistake presence for protection until the app is
behind TLS. ``X-Content-Type-Options: nosniff`` stops the browser
guessing a response's type: without it, a browser can decide your
``text/plain`` upload is actually HTML and run it as a page — the
classic stored-XSS-via-upload. ``X-Frame-Options: DENY`` stops the
page being framed at all, which stops clickjacking (an invisible
iframe tricking a click onto your page). ``Content-Security-Policy``
(CSP) is the strongest of the six: ``default-src 'self'`` means the
page may only load resources from its own origin — no inline scripts,
no third-party scripts — so even if an attacker injects a ``<script>``
tag, the browser refuses to run it. ``Referrer-Policy`` limits what
the browser tells the next site (``strict-origin-when-cross-origin``
sends only the origin, not the full URL, to other sites). ``Permissions-
Policy`` switches browser features off by default (``camera=()`` means
"this page may never use the camera"), so a compromised script cannot
reach them.

(b) **One middleware, endpoint-set headers win.** ``@app.middleware(
"http")`` runs after the endpoint returns, so it sees the final
response and can add what is missing. The rule here is simple:
``response.headers.setdefault(name, value)`` — the middleware only
fills in headers the endpoint did not set itself. That is what lets
``/api/admin`` tighten its own CSP (``default-src 'none'``) without
the middleware overwriting it back to the default. The same rule is
why the middleware never *removes* a header an endpoint set. If you
set headers in a decorator or a dependency instead, keep the same
rule: defaults fill gaps, explicit choices win.

(c) **Exemptions are per route, and each one has a reason.** Three
routes get less than the full set, and none of them is an accident.
``/health`` is probed by machines, not rendered by browsers, so it
gets only ``X-Content-Type-Options`` and ``Referrer-Policy`` — HSTS,
CSP, frame options and permissions are browser protections, and
sending them on a probe response is noise that hides the signal.
``/embed`` is a widget page meant to be framed by a partner site, so
it drops ``X-Frame-Options`` (``DENY`` would break the embed) and its
CSP allows framing only from ``https://partner.example.com`` — never
``*``, which would re-open the clickjacking hole for everyone.
``/docs``, ``/redoc`` and ``/openapi.json`` — FastAPI's own docs pages
— are exempt from CSP and ``X-Frame-Options``: Swagger UI loads its
JavaScript from a CDN and runs inline scripts, so ``default-src
'self'`` would break the docs page entirely. Docs pages are developer
tools, not user-facing pages; in production, serve them behind auth
or with a CSP that allows the CDN explicitly, instead of shipping the
exemption to real users. Everything else — including 404s, because the
middleware runs on every response — gets the full set.

(d) **Checking headers from the client — and what the tests prove.**
``curl -i`` shows the headers on any response; ``curl -I`` shows
them for a HEAD request. There is no TestClient gotcha here like the
one in 44 (headers are not decompressed or rewritten), but there is a
trap of a different kind: header names are case-insensitive on the
wire, and httpx lowercases them in ``response.headers``, so the tests
assert on lowercase names. The tests below check the exact value of
every header on ``/api/data``, the *absence* of headers on ``/health``
and ``/embed`` (absence is the feature there), the docs exemption,
the admin override surviving the middleware, and that a 404 still
carries the full set — a missing page is still a page a browser can
be tricked by.

Run:
    fastapi dev 45_security_response_headers.py   # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /45/,
    # /45/api/data, /45/health, /45/embed, /45/api/admin, /45/policy.

Try:
    curl -i http://127.0.0.1:8000/api/data
         -> 200, Strict-Transport-Security, X-Content-Type-Options:
            nosniff, X-Frame-Options: DENY, Content-Security-Policy,
            Referrer-Policy, Permissions-Policy
    curl -i http://127.0.0.1:8000/health
         -> 200, only X-Content-Type-Options and Referrer-Policy
    curl -i http://127.0.0.1:8000/embed
         -> 200, no X-Frame-Options, Content-Security-Policy allows
            framing from https://partner.example.com only
    curl -i http://127.0.0.1:8000/docs
         -> 200, no Content-Security-Policy, no X-Frame-Options
            (Swagger UI needs its CDN scripts and inline scripts)
    curl -i http://127.0.0.1:8000/api/admin
         -> 200, Content-Security-Policy: default-src 'none' — the
            endpoint's stricter value, not the middleware default
    curl -i http://127.0.0.1:8000/nope
         -> 404, still carries the full security header set
    curl http://127.0.0.1:8000/policy
         -> 200 {"strict_transport_security": "max-age=31536000; ...", ...}

Try the docs page, then the tests: pytest 45_security_response_headers.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI(title="45 — Security response headers")

# The default set, sent on every response unless a route opts out
# (see below) or the endpoint set the header itself (setdefault
# rule: an explicit choice always wins over the default).
HSTS = "max-age=31536000; includeSubDomains"
NOSNIFF = "nosniff"
DENY_FRAMING = "DENY"
CSP_DEFAULT = "default-src 'self'; frame-ancestors 'none'"
REFERRER_POLICY = "strict-origin-when-cross-origin"
PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=()"

# The embeddable widget page may be framed, but only by this one
# partner origin — never "*", which would re-open clickjacking.
EMBED_ORIGIN = "https://partner.example.com"
CSP_EMBED = f"default-src 'self'; frame-ancestors {EMBED_ORIGIN}"

# The admin endpoint tightens its own policy; the middleware must
# not overwrite it (setdefault rule, tested below).
CSP_ADMIN = "default-src 'none'; frame-ancestors 'none'"

# FastAPI's own docs pages: Swagger UI loads JavaScript from a CDN
# and runs inline scripts, so "default-src 'self'" would break
# them. They are developer tools, not user-facing pages — exempt
# them from CSP and X-Frame-Options, keep the rest.
DOCS_PATHS = {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}

# Health probes are machine-to-machine: no browser ever renders
# them, so browser protections are noise there. Keep only the two
# headers that still matter for a probe response.
HEALTH_HEADERS = {
    "X-Content-Type-Options": NOSNIFF,
    "Referrer-Policy": REFERRER_POLICY,
}

DEFAULT_HEADERS = {
    "Strict-Transport-Security": HSTS,
    "X-Content-Type-Options": NOSNIFF,
    "X-Frame-Options": DENY_FRAMING,
    "Content-Security-Policy": CSP_DEFAULT,
    "Referrer-Policy": REFERRER_POLICY,
    "Permissions-Policy": PERMISSIONS_POLICY,
}


@app.middleware("http")
async def security_headers(request, call_next):
    """Add the default security headers to every response, with
    per-route exemptions. Runs after the endpoint, so it sees the
    final response — including 404s — and `setdefault` keeps any
    header the endpoint set itself."""
    response = await call_next(request)
    # Under the hub (main.py) this app is mounted at /45, so
    # request.url.path is "/45/health" while the route itself is
    # "/health". Strip root_path so the exemptions below match
    # both standalone and mounted. Standalone root_path is "".
    root_path = request.scope.get("root_path", "")
    path = request.url.path
    if root_path and path.startswith(root_path):
        path = path[len(root_path):] or "/"
    if path == "/health":
        for name, value in HEALTH_HEADERS.items():
            response.headers.setdefault(name, value)
        return response
    if path == "/embed":
        # No X-Frame-Options (the page is meant to be framed),
        # and a CSP that allows framing only from the partner.
        response.headers.setdefault("Strict-Transport-Security", HSTS)
        response.headers.setdefault("X-Content-Type-Options", NOSNIFF)
        response.headers.setdefault("Content-Security-Policy", CSP_EMBED)
        response.headers.setdefault("Referrer-Policy", REFERRER_POLICY)
        response.headers.setdefault("Permissions-Policy", PERMISSIONS_POLICY)
        return response
    for name, value in DEFAULT_HEADERS.items():
        if path in DOCS_PATHS and name in (
            "Content-Security-Policy",
            "X-Frame-Options",
        ):
            continue
        response.headers.setdefault(name, value)
    return response


@app.get("/")
async def index():
    """A plain JSON index: the full default header set applies,
    because there is nothing special about this route."""
    return {
        "message": "Security response headers demo",
        "endpoints": ["/api/data", "/health", "/embed", "/api/admin", "/policy"],
    }


@app.get("/api/data")
async def api_data():
    """A normal API response: the full default header set. This is
    the route the tests use to pin down the exact header values."""
    return {"data": "sensitive stuff, sent with a strict default policy"}


@app.get("/health")
async def health():
    """Liveness probe (see also 41): minimal headers only. A load
    balancer does not render pages, so HSTS, CSP, frame options
    and permissions are left off — deliberately, not by omission."""
    return {"status": "ok"}


@app.get("/embed", response_class=HTMLResponse)
async def embed():
    """An embeddable widget page: no X-Frame-Options, and a CSP
    whose frame-ancestors allows exactly one partner origin. If
    this page sent DENY like the rest, the partner's iframe would
    render blank — the exemption is the feature."""
    return """<!doctype html>
<html><head><meta charset="utf-8"><title>Widget</title></head>
<body><h1>Partner widget</h1><p>This page is meant to be framed.</p></body></html>"""


@app.get("/api/admin")
async def api_admin():
    """An admin endpoint that tightens its own CSP to 'none' — the
    strictest policy there is. The middleware's setdefault rule
    keeps this value: the endpoint's explicit choice wins over the
    default, and the test proves it."""
    from fastapi.responses import JSONResponse

    return JSONResponse(
        content={"admin": True},
        headers={"Content-Security-Policy": CSP_ADMIN},
    )


@app.get("/policy")
async def policy():
    """Report the configured header values and the exemption rules,
    so a client can check what it is allowed to expect before it
    asks — the same idea as /limits in 44."""
    return {
        "strict_transport_security": HSTS,
        "x_content_type_options": NOSNIFF,
        "x_frame_options": DENY_FRAMING,
        "content_security_policy": CSP_DEFAULT,
        "referrer_policy": REFERRER_POLICY,
        "permissions_policy": PERMISSIONS_POLICY,
        "embed_origin": EMBED_ORIGIN,
        "content_security_policy_embed": CSP_EMBED,
        "content_security_policy_admin": CSP_ADMIN,
        "health_headers": sorted(HEALTH_HEADERS),
        "docs_exempt_from": ["Content-Security-Policy", "X-Frame-Options"],
    }


# ---------------------------------------------------------------------------
# Tests — run: pytest 45_security_response_headers.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)

# Header names are lowercased by httpx in response.headers.
FULL_HEADERS = {
    "strict-transport-security": HSTS,
    "x-content-type-options": NOSNIFF,
    "x-frame-options": DENY_FRAMING,
    "content-security-policy": CSP_DEFAULT,
    "referrer-policy": REFERRER_POLICY,
    "permissions-policy": PERMISSIONS_POLICY,
}


def test_api_data_has_all_six_headers_with_exact_values():
    response = client.get("/api/data")
    assert response.status_code == 200
    for name, value in FULL_HEADERS.items():
        assert response.headers[name] == value


def test_index_has_full_header_set():
    response = client.get("/")
    assert response.status_code == 200
    for name, value in FULL_HEADERS.items():
        assert response.headers[name] == value


def test_health_has_only_minimal_headers():
    # The exemption is the feature: browser protections are left
    # off a machine-to-machine probe on purpose.
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["x-content-type-options"] == NOSNIFF
    assert response.headers["referrer-policy"] == REFERRER_POLICY
    for name in (
        "strict-transport-security",
        "x-frame-options",
        "content-security-policy",
        "permissions-policy",
    ):
        assert name not in response.headers


def test_docs_exempt_from_csp_and_frame_options_only():
    # Swagger UI needs its CDN scripts and inline scripts, so
    # CSP + X-Frame-Options are skipped — everything else stays.
    response = client.get("/docs")
    assert response.status_code == 200
    assert "content-security-policy" not in response.headers
    assert "x-frame-options" not in response.headers
    assert response.headers["strict-transport-security"] == HSTS
    assert response.headers["x-content-type-options"] == NOSNIFF
    assert response.headers["referrer-policy"] == REFERRER_POLICY
    assert response.headers["permissions-policy"] == PERMISSIONS_POLICY


def test_openapi_json_exempt_from_csp_and_frame_options():
    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert "content-security-policy" not in response.headers
    assert "x-frame-options" not in response.headers
    assert response.headers["x-content-type-options"] == NOSNIFF


def test_embed_has_no_frame_options_and_partner_only_csp():
    response = client.get("/embed")
    assert response.status_code == 200
    assert "x-frame-options" not in response.headers
    assert response.headers["content-security-policy"] == CSP_EMBED
    assert EMBED_ORIGIN in response.headers["content-security-policy"]
    assert "*" not in response.headers["content-security-policy"]
    # The rest of the default set still applies.
    assert response.headers["strict-transport-security"] == HSTS
    assert response.headers["x-content-type-options"] == NOSNIFF
    assert response.headers["permissions-policy"] == PERMISSIONS_POLICY


def test_admin_endpoint_stricter_csp_wins_over_default():
    # The endpoint set its own CSP; the middleware's setdefault
    # rule must not overwrite it with the looser default.
    response = client.get("/api/admin")
    assert response.status_code == 200
    assert response.headers["content-security-policy"] == CSP_ADMIN
    assert response.headers["x-frame-options"] == DENY_FRAMING


def test_not_found_still_carries_full_header_set():
    # The middleware runs on every response, including 404s — a
    # missing page is still a page a browser can be tricked by.
    response = client.get("/nope")
    assert response.status_code == 404
    for name, value in FULL_HEADERS.items():
        assert response.headers[name] == value


def test_hsts_value_includes_subdomains_and_one_year():
    response = client.get("/api/data")
    hsts = response.headers["strict-transport-security"]
    assert hsts.startswith("max-age=31536000")
    assert "includeSubDomains" in hsts


def test_policy_reports_config():
    response = client.get("/policy")
    assert response.status_code == 200
    assert response.json() == {
        "strict_transport_security": HSTS,
        "x_content_type_options": NOSNIFF,
        "x_frame_options": DENY_FRAMING,
        "content_security_policy": CSP_DEFAULT,
        "referrer_policy": REFERRER_POLICY,
        "permissions_policy": PERMISSIONS_POLICY,
        "embed_origin": EMBED_ORIGIN,
        "content_security_policy_embed": CSP_EMBED,
        "content_security_policy_admin": CSP_ADMIN,
        "health_headers": sorted(HEALTH_HEADERS),
        "docs_exempt_from": ["Content-Security-Policy", "X-Frame-Options"],
    }


def test_exemptions_hold_when_mounted_under_hub_prefix():
    # Regression test for a real bug found while verifying: under
    # the hub this app is mounted at /45, so request.url.path is
    # "/45/health" — the middleware must strip root_path before
    # matching, or every exemption silently stops working.
    hub = FastAPI()
    hub.mount("/45", app)
    mounted = TestClient(hub, raise_server_exceptions=False)
    health = mounted.get("/45/health")
    assert health.status_code == 200
    assert "strict-transport-security" not in health.headers
    assert "content-security-policy" not in health.headers
    assert "x-frame-options" not in health.headers
    assert health.headers["x-content-type-options"] == NOSNIFF
    docs = mounted.get("/45/docs")
    assert docs.status_code == 200
    assert "content-security-policy" not in docs.headers
    assert "x-frame-options" not in docs.headers
    embed = mounted.get("/45/embed")
    assert embed.status_code == 200
    assert "x-frame-options" not in embed.headers
    assert embed.headers["content-security-policy"] == CSP_EMBED
