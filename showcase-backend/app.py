"""Unified FastAPI Cloud Run showcase gateway for Python-Apps-Collection.

Safely mounts the numbered FastAPI Guide apps (04-FastApi-Guide/awesome-project)
under /guide/<NN>, serves banking analytics derived from the 3,000-row dataset,
and adds browser-friendly CORS with exposed headers (ETag, X-Request-Id, Retry-After).
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
import time
import types
from collections import deque
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

ROOT = Path(__file__).resolve().parent.parent
GUIDE_DIR = ROOT / "04-FastApi-Guide" / "awesome-project"
BANKING_JSON = ROOT / "docs" / "banking-stats.json"

os.environ.setdefault("FASTAPI_ENV", "development")

# Allowlist only stateless / bounded FastAPI guide modules for public Cloud Run hosting.
# Excludes disk uploaders (09), WebSockets (28), SQLite writers (17), and blocking sleeps (32).
SAFE_SHOWCASE_MODULES = frozenset({"27", "31", "33", "35", "36", "37", "38", "39", "40"})

MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", str(32 * 1024)))
RATE_LIMIT_WINDOW_SEC = int(os.environ.get("RATE_LIMIT_WINDOW_SEC", "60"))
RATE_LIMIT_PER_IP_MAX = int(os.environ.get("RATE_LIMIT_PER_IP_MAX", "60"))
WRITE_RATE_LIMIT_MAX = int(os.environ.get("WRITE_RATE_LIMIT_MAX", "20"))
RATE_LIMIT_GLOBAL_MAX = int(os.environ.get("RATE_LIMIT_GLOBAL_MAX", "240"))
MAX_IP_BUCKETS = 2000

_ip_hits: dict[str, deque[float]] = {}
_write_hits: dict[str, deque[float]] = {}
_global_hits: deque[float] = deque()

if str(GUIDE_DIR) not in sys.path:
    sys.path.insert(0, str(GUIDE_DIR))


def _ensure_pytest_shim():
    """Provide a no-op pytest stub only when pytest is absent in slim production containers."""
    if "pytest" in sys.modules:
        return
    try:
        if importlib.util.find_spec("pytest") is not None:
            return
    except (ImportError, ValueError):
        # find_spec raises ValueError if sys.modules["pytest"] was explicitly blocked (e.g., tests)
        # or ImportError if a custom MetaPathFinder blocks pytest
        pass

    shim = types.ModuleType("pytest")

    def _noop_decorator(*args, **kwargs):
        if len(args) == 1 and callable(args[0]) and not kwargs:
            return args[0]
        return lambda func: func

    class _MarkShim:
        def __getattr__(self, _name):
            return lambda *a, **kw: (lambda func: func)

    shim.fixture = _noop_decorator
    shim.mark = _MarkShim()
    shim.raises = lambda *a, **kw: None
    sys.modules["pytest"] = shim


def _reset_guardrails():
    _ip_hits.clear()
    _write_hits.clear()
    _global_hits.clear()


def discover_guide_examples():
    _ensure_pytest_shim()
    examples = []
    skipped = []
    local_only = []
    if not GUIDE_DIR.is_dir():
        return examples, skipped, local_only

    for path in sorted(GUIDE_DIR.glob("[0-9][0-9]_*")):
        if path.is_file() and path.suffix == ".py":
            module_name = path.stem
        elif path.is_dir() and (path / "main.py").is_file():
            module_name = f"{path.name}.main"
        else:
            continue

        number = path.name[:2]
        name = path.stem if path.is_file() else path.name
        if number not in SAFE_SHOWCASE_MODULES:
            local_only.append(
                {
                    "number": number,
                    "name": name,
                    "reason": "disabled in public showcase for resource safety",
                }
            )
            continue

        try:
            mod = importlib.import_module(module_name)
            sub_app = getattr(mod, "app", None)
            if not isinstance(sub_app, FastAPI):
                continue
            doc = (mod.__doc__ or "").strip().splitlines()
            summary = doc[0].strip() if doc else ""
            examples.append(
                {
                    "number": number,
                    "name": name,
                    "summary": summary,
                    "app": sub_app,
                    "module": mod,
                    "mount_path": f"/guide/{number}",
                }
            )
        except Exception as exc:
            skipped.append({"number": number, "name": name, "reason": str(exc)})
    return examples, skipped, local_only


EXAMPLES, SKIPPED, LOCAL_ONLY = discover_guide_examples()
MOUNTED_MODULES = {ex["number"]: ex["module"] for ex in EXAMPLES}


class _BodyTooLargeError(Exception):
    pass


def _extract_client_ip(scope) -> str:
    for name, value in scope.get("headers", ()):
        if name.lower() == b"x-forwarded-for":
            raw = value.decode("latin-1")
            parts = [p.strip() for p in raw.split(",") if p.strip()]
            if parts:
                # Google Front End appends the real external client IP last.
                return parts[-1]
    client = scope.get("client")
    return client[0] if client else "unknown"


def _prune(q: deque[float], now: float) -> None:
    cutoff = now - RATE_LIMIT_WINDOW_SEC
    while q and q[0] <= cutoff:
        q.popleft()


def _check_bucket(buckets: dict[str, deque[float]], ip: str, limit: int, now: float) -> bool:
    bucket = buckets.get(ip)
    if bucket is None:
        if len(buckets) >= MAX_IP_BUCKETS:
            buckets.pop(next(iter(buckets)), None)
        bucket = deque()
        buckets[ip] = bucket
    else:
        _prune(bucket, now)
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


def _check_rate_limit(ip: str, is_write: bool) -> bool:
    now = time.monotonic()
    _prune(_global_hits, now)
    if len(_global_hits) >= RATE_LIMIT_GLOBAL_MAX:
        return False
    if not _check_bucket(_ip_hits, ip, RATE_LIMIT_PER_IP_MAX, now):
        return False
    if is_write and not _check_bucket(_write_hits, ip, WRITE_RATE_LIMIT_MAX, now):
        return False
    _global_hits.append(now)
    return True


async def _send_json_error(send, status: int, detail: str, extra_headers=None):
    body = json.dumps({"detail": detail}).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"no-referrer"),
        (b"cache-control", b"no-store"),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class ShowcaseSafetyMiddleware:
    """Pure ASGI middleware enforcing rate limits, payload caps, route caps, and security headers."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        path = scope.get("path", "")

        response_started = False

        async def send_with_headers(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                hdrs = list(message.get("headers", []))
                existing = {k.lower() for k, _ in hdrs}
                defaults = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                ]
                for k, v in defaults:
                    if k not in existing:
                        hdrs.append((k, v))
                message = {**message, "headers": hdrs}
            await send(message)

        if method == "OPTIONS" or path == "/health":
            await self.app(scope, receive, send_with_headers)
            return

        is_write = method in ("POST", "PUT", "PATCH", "DELETE")
        ip = _extract_client_ip(scope)
        if not _check_rate_limit(ip, is_write):
            await _send_json_error(
                send,
                429,
                "Too many requests — please wait before retrying.",
                extra_headers=[(b"retry-after", b"60")],
            )
            return

        # Check Content-Length upfront on writes
        for name, value in scope.get("headers", ()):
            if name.lower() == b"content-length":
                try:
                    if int(value.decode("ascii")) > MAX_BODY_BYTES:
                        await _send_json_error(
                            send,
                            413,
                            f"Request body exceeds {MAX_BODY_BYTES // 1024} KB showcase limit",
                        )
                        return
                except ValueError:
                    pass

        # Route-specific safety/capacity caps
        if method == "GET" and path == "/guide/37/export/big.csv":
            qs = parse_qs(scope.get("query_string", b"").decode("latin-1"))
            if "rows" in qs:
                try:
                    if int(qs["rows"][0]) > 500:
                        await _send_json_error(
                            send,
                            400,
                            "Public showcase caps big.csv at 500 rows to protect bandwidth",
                        )
                        return
                except ValueError:
                    pass
        elif method == "POST" and path == "/guide/36/register":
            mod36 = MOUNTED_MODULES.get("36")
            if len(getattr(mod36, "users", {})) >= 100:
                await _send_json_error(send, 429, "Showcase demo capacity reached (100 users)")
                return
        elif method == "POST" and path == "/guide/39/items":
            mod39 = MOUNTED_MODULES.get("39")
            if len(getattr(mod39, "ITEMS", {})) >= 50:
                await _send_json_error(send, 429, "Showcase demo capacity reached (50 items)")
                return
        elif method == "POST" and path == "/guide/33/v2/products":
            mod33 = MOUNTED_MODULES.get("33")
            if len(getattr(mod33, "STORE", [])) >= 50:
                await _send_json_error(send, 429, "Showcase demo capacity reached (50 products)")
                return
        elif method == "POST" and path == "/guide/40/orders":
            mod40 = MOUNTED_MODULES.get("40")
            if (
                len(getattr(mod40, "ORDERS", {})) >= 50
                or len(getattr(mod40, "IDEMPOTENCY", {})) >= 100
            ):
                await _send_json_error(
                    send,
                    429,
                    "Showcase demo capacity reached (50 orders / 100 keys)",
                )
                return

        received_bytes = 0

        async def capped_receive():
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > MAX_BODY_BYTES:
                    raise _BodyTooLargeError()
            return message

        try:
            await self.app(scope, capped_receive, send_with_headers)
        except _BodyTooLargeError:
            if not response_started:
                await _send_json_error(
                    send,
                    413,
                    f"Request body exceeds {MAX_BODY_BYTES // 1024} KB showcase limit",
                )


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with AsyncExitStack() as stack:
        for ex in EXAMPLES:
            try:
                await stack.enter_async_context(ex["app"].router.lifespan_context(ex["app"]))
            except Exception as exc:
                import logging

                logging.getLogger(__name__).warning("Lifespan skipped for %s: %s", ex["number"], exc)
        yield


app = FastAPI(
    title="Python-Apps-Collection Showcase Gateway",
    version="1.0.0",
    lifespan=lifespan,
)

allowed_origins = [
    o.strip()
    for o in os.environ.get(
        "ALLOWED_ORIGINS",
        "https://allen5288.github.io,http://localhost:3000,http://127.0.0.1:8080",
    ).split(",")
    if o.strip()
]

# Register ShowcaseSafetyMiddleware BEFORE CORSMiddleware so CORSMiddleware stays outermost
# and injects CORS headers onto 413 / 429 / 400 guardrail responses as well.
app.add_middleware(ShowcaseSafetyMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["ETag", "X-Request-Id", "Retry-After", "Content-Disposition", "X-Process-Time", "Idempotency-Replayed"],
)

for ex in EXAMPLES:
    app.mount(ex["mount_path"], ex["app"], name=f"guide_{ex['number']}")


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "python-apps-showcase",
        "region": "us-central1" if os.environ.get("K_SERVICE") else "local",
        "mounted_examples": len(EXAMPLES),
        "skipped_examples": len(SKIPPED),
        "local_only_examples": len(LOCAL_ONLY),
    }


@app.get("/api/catalog")
def catalog():
    return {
        "mounted": [
            {
                "number": ex["number"],
                "name": ex["name"],
                "summary": ex["summary"],
                "mount_path": ex["mount_path"],
            }
            for ex in EXAMPLES
        ],
        "local_only": LOCAL_ONLY,
        "skipped": SKIPPED,
    }


@app.get("/api/banking-summary")
def banking_summary():
    if BANKING_JSON.is_file():
        return json.loads(BANKING_JSON.read_text(encoding="utf-8"))
    return {"error": "banking-stats.json not found"}
