import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from middlewares.exception_handlers import catch_exception_middleware
from routes.ask_question import router as ask_router
from routes.upload_pdfs import router as upload_router

app = FastAPI(
    title="Medical Assistant API",
    description="API for Medical AI Assistant",
    version="1.0.0",
)

allowed_origins = [
    o.strip()
    for o in os.getenv("ALLOWED_ORIGINS", "http://localhost:8501,http://127.0.0.1:8501").split(",")
    if o.strip()
]

# Avoid wildcard "*" with allow_credentials=True.
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials="*" not in allowed_origins,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)


@app.middleware("http")
async def security_headers_middleware(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


# middleware exception handlers
app.middleware("http")(catch_exception_middleware)

# routers
# 1. upload pdf document
app.include_router(upload_router)

# 2. asking query
app.include_router(ask_router)
