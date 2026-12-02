"""36 — Background tasks, the production pattern: 202 now, work after the response.

Example 21 showed the mechanism — declare ``BackgroundTasks`` and
``add_task()`` — and the one-line rule: use it for small work, use a
real queue for heavy work. This file shows the pattern that makes
background tasks safe to rely on in a real endpoint, using the same
user-registration flow as the AsyncUserRegisterApi (AWS / Azure /
GCP repos): the client registers, gets a 202 straight away, and the
welcome email plus the audit log happen in the background.

The three pieces 21 did not have, and the three things that go
wrong when they are missing:

- **202 + a task id, not a bare 200.** ``POST /register`` returns
  ``202 Accepted`` with a ``task_id`` the client can poll. 202 says
  "we took the job" — it does not say the job is done. A 200 would
  be a lie the moment the email send fails, because the client
  already went home believing it worked.
- **A status endpoint.** ``GET /tasks/{task_id}`` reports queued /
  running / done / failed, with the error when it failed. Without
  it, a failed welcome email is invisible: the user never gets the
  email, nobody gets an error, and support finds out from the
  customer, days later.
- **The task records its own failure.** The background function
  wraps its work in try/except and writes ``failed`` + the reason
  into the task record. An uncaught exception in a background task
  is logged by the server and then gone — the endpoint already
  returned 202, so there is no response left to carry the error.
  The task record is where the error has to live.

Two rules that decide whether this pattern is honest:

- **Validate before you queue.** The duplicate-email check (409)
  and the request validation (422) happen in the endpoint, before
  the task is added. A background task cannot return a 409 — the
  response is already sent — so anything the client did wrong must
  be caught up front.
- **The task must be idempotent enough to retry.** The welcome
  email is recorded in ``sent_emails`` and the audit entry in
  ``audit_log``; sending the same welcome twice is harmless, and
  the registration itself is a single in-memory write keyed by
  email. If the worker crashes after sending the email but before
  marking the task done, a retry sends a duplicate welcome — a
  duplicate email is annoying, a lost registration is a bug, so
  the design tolerates the duplicate.

The stores here are in-memory dicts/lists, the same as the other
guide examples — this file is about the pattern, not the database.
Swap them for a real table (17) and a real queue (Celery / arq)
when the work outgrows one process; the endpoint shape — 202,
task id, pollable status — stays the same.

Run:
    fastapi dev 36_background_tasks_register.py   # -> http://127.0.0.1:8000/docs

Try:
    POST /register  {"email": "allen@example.com", "name": "Allen"}
        -> 202 {"task_id": "...", "status": "queued", ...}
    GET  /tasks/{task_id}   -> {"status": "done", ...} once the email is sent
    GET  /tasks             -> every task this process has run

Try the docs page, then the tests: pytest 36_background_tasks_register.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import BackgroundTasks, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

app = FastAPI(title="36 — Background tasks: 202 now, work after the response")

# In-memory stores, guide-example style. In a real service these
# are tables (17): users by email, one row per background task, one
# row per audit event. The pattern does not change, only the store.
users: dict[str, dict] = {}
tasks: dict[str, dict] = {}
sent_emails: list[dict] = []
audit_log: list[dict] = []


class RegisterRequest(BaseModel):
    """What the client sends. Validated here, in the endpoint —
    a background task cannot return a 422, so nothing the client
    did wrong may be discovered after the 202."""

    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    name: str = Field(min_length=1, max_length=100)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _send_welcome_email(email: str, name: str) -> None:
    """The slow, fallible part — in real life an SMTP / SES /
    SendGrid call. Here it records the send, and fails on purpose
    for the ``fail.example`` domain so the failure path is testable
    without a mail server."""
    if email.endswith("@fail.example"):
        raise RuntimeError("welcome email provider rejected the address")
    sent_emails.append({"to": email, "subject": f"Welcome, {name}!", "sent_at": _now()})


def _run_registration_task(task_id: str, email: str, name: str) -> None:
    """The background task itself. It owns its failure: anything
    that raises is caught here and written into the task record,
    because there is no response left to carry the error."""
    tasks[task_id]["status"] = "running"
    try:
        _send_welcome_email(email, name)
        audit_log.append(
            {"event": "user.registered", "email": email, "task_id": task_id, "at": _now()}
        )
    except Exception as exc:  # noqa: BLE001 — the task must record, not crash
        tasks[task_id]["status"] = "failed"
        tasks[task_id]["error"] = str(exc)
        audit_log.append(
            {
                "event": "user.registration_failed",
                "email": email,
                "task_id": task_id,
                "error": str(exc),
                "at": _now(),
            }
        )
        return
    tasks[task_id]["status"] = "done"


@app.post("/register", status_code=202)
async def register(payload: RegisterRequest, background_tasks: BackgroundTasks):
    """Take the registration, return 202 immediately, do the slow
    work after the response. The duplicate check runs here, before
    the task is queued — a background task cannot return a 409."""
    if payload.email in users:
        return JSONResponse(
            status_code=409, content={"detail": "email already registered"}
        )
    task_id = uuid.uuid4().hex[:12]
    users[payload.email] = {"email": payload.email, "name": payload.name}
    tasks[task_id] = {
        "task_id": task_id,
        "email": payload.email,
        "status": "queued",
        "error": None,
        "created_at": _now(),
    }
    background_tasks.add_task(_run_registration_task, task_id, payload.email, payload.name)
    return {
        "task_id": task_id,
        "status": "queued",
        "email": payload.email,
        "check": f"/tasks/{task_id}",
    }


@app.get("/tasks/{task_id}")
async def get_task(task_id: str):
    """Poll the job the 202 pointed at. ``done`` means the welcome
    email was sent and the audit entry written; ``failed`` carries
    the reason — the client, or support, can act on it."""
    task = tasks.get(task_id)
    if task is None:
        return JSONResponse(status_code=404, content={"detail": "unknown task_id"})
    return task


@app.get("/tasks")
async def list_tasks():
    """Every task this process has run, newest first. The ops view:
    a failed task here is a job to retry, not a mystery."""
    return sorted(tasks.values(), key=lambda t: t["created_at"], reverse=True)


# ---------------------------------------------------------------------------
# Tests — run: pytest 36_background_tasks_register.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _reset_stores():
    """Each test starts from empty stores — the module-level dicts
    are shared by every test in this file, same as in the app."""
    users.clear()
    tasks.clear()
    sent_emails.clear()
    audit_log.clear()


def test_register_returns_202_with_a_task_id():
    response = client.post(
        "/register", json={"email": "allen@example.com", "name": "Allen"}
    )
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued"
    assert body["email"] == "allen@example.com"
    assert body["check"] == f"/tasks/{body['task_id']}"


def test_task_finishes_and_email_and_audit_are_recorded():
    task_id = client.post(
        "/register", json={"email": "allen@example.com", "name": "Allen"}
    ).json()["task_id"]
    # TestClient runs the background task before returning, so by
    # the time the 202 arrives the work is done. In production the
    # client gets the 202 first and polls until it sees "done".
    task = client.get(f"/tasks/{task_id}").json()
    assert task["status"] == "done"
    assert task["error"] is None
    assert len(sent_emails) == 1
    assert sent_emails[0]["to"] == "allen@example.com"
    assert sent_emails[0]["subject"] == "Welcome, Allen!"
    assert [e["event"] for e in audit_log] == ["user.registered"]


def test_duplicate_email_is_409_before_any_task_is_queued():
    client.post("/register", json={"email": "allen@example.com", "name": "Allen"})
    response = client.post(
        "/register", json={"email": "allen@example.com", "name": "Allen again"}
    )
    assert response.status_code == 409
    assert len(tasks) == 1  # the second request queued nothing


def test_invalid_email_is_422():
    response = client.post("/register", json={"email": "not-an-email", "name": "Allen"})
    assert response.status_code == 422
    assert tasks == {}


def test_failed_email_marks_the_task_failed_not_lost():
    task_id = client.post(
        "/register", json={"email": "nobody@fail.example", "name": "Nobody"}
    ).json()["task_id"]
    task = client.get(f"/tasks/{task_id}").json()
    assert task["status"] == "failed"
    assert "rejected the address" in task["error"]
    assert sent_emails == []
    assert [e["event"] for e in audit_log] == ["user.registration_failed"]


def test_unknown_task_is_404():
    response = client.get("/tasks/does-not-exist")
    assert response.status_code == 404


def test_list_tasks_is_newest_first():
    first = client.post(
        "/register", json={"email": "a@example.com", "name": "A"}
    ).json()["task_id"]
    second = client.post(
        "/register", json={"email": "b@example.com", "name": "B"}
    ).json()["task_id"]
    listed = client.get("/tasks").json()
    assert [t["task_id"] for t in listed] == [second, first]
