"""Unified FastAPI Cloud Run showcase gateway for Python-Apps-Collection.

Safely mounts the numbered FastAPI Guide apps (04-FastApi-Guide/awesome-project)
under /guide/<NN>, serves banking analytics derived from the 3,000-row dataset,
and adds browser-friendly CORS with exposed headers (ETag, X-Request-Id, Retry-After).
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

ROOT = Path(__file__).resolve().parent.parent
GUIDE_DIR = ROOT / "04-FastApi-Guide" / "awesome-project"
BANKING_JSON = ROOT / "docs" / "banking-stats.json"

os.environ.setdefault("FASTAPI_ENV", "development")

if str(GUIDE_DIR) not in sys.path:
    sys.path.insert(0, str(GUIDE_DIR))


def discover_guide_examples():
    examples = []
    skipped = []
    if not GUIDE_DIR.is_dir():
        return examples, skipped

    for path in sorted(GUIDE_DIR.glob("[0-9][0-9]_*")):
        if path.is_file() and path.suffix == ".py":
            module_name = path.stem
        elif path.is_dir() and (path / "main.py").is_file():
            module_name = f"{path.name}.main"
        else:
            continue

        number = path.name[:2]
        name = path.stem if path.is_file() else path.name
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
                    "mount_path": f"/guide/{number}",
                }
            )
        except Exception as exc:
            skipped.append({"number": number, "name": name, "reason": str(exc)})
    return examples, skipped


EXAMPLES, SKIPPED = discover_guide_examples()


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with AsyncExitStack() as stack:
        for ex in EXAMPLES:
            try:
                await stack.enter_async_context(ex["app"].router.lifespan_context(ex["app"]))
            except Exception:
                pass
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

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["ETag", "X-Request-Id", "Retry-After", "Content-Disposition", "X-Process-Time"],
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
        "skipped": SKIPPED,
    }


@app.get("/api/banking-summary")
def banking_summary():
    if BANKING_JSON.is_file():
        return json.loads(BANKING_JSON.read_text(encoding="utf-8"))
    return {"error": "banking-stats.json not found"}
