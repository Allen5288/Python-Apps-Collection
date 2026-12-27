# /// script
# requires-python = ">=3.13"
# dependencies = [
#   "httpx==0.29.0",
#   "primitive-fastapi-forecast-demo @ https://github.com/primitivesystemsdev/examples/releases/download/python-worker-fbc17a67/primitive_fastapi_forecast_demo-0.0.5-py3-none-any.whl#sha256=b98ca667c48d3000dc0000b0ea98b3fd9a1c6f4d82e5fd43765f811a21327ea4",
# ]
# ///
"""What survives a forced stop before the 202? A local exercise after lesson 59.

Review the dependencies above, then run `uv run --script recover_after_shutdown.py`.
This standalone test uses a temporary private SQLite file and in-process HTTP.
No server listens. Only a disposable child exits abruptly. No timeouts or signals
are needed to trigger the stop.

The calculation finds the fewest invoices that add up to a payment.
Use repeatable work only. A worker could stop before saving its answer.
"""

import asyncio
import hashlib
import multiprocessing
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import FastAPI
from first_worker.app_jobs.jobs import Jobs, encode
from first_worker.app_jobs.routes import reports
from httpx import ASGITransport, AsyncClient

URL = "/reports/march"
BATCHES = {
    1: {"invoices": [40, 60], "payment": 100},
    2: {"invoices": [100], "payment": 100},
}


def app_for(path: Path, owner: int, *, can_save: bool = False) -> FastAPI:
    # Each app stands in for one signed-in session. Never trust a caller's owner ID.
    revision = Jobs(path).revision

    def approved(user: int, key: str, version: str, batch: dict) -> bool:
        return (
            can_save and user == owner and key == "march"
            and version == revision and batch == BATCHES[owner]
        )

    app = FastAPI()
    app.include_router(reports(path, lambda: owner, approved))
    return app


def client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", trust_env=False)


def _submit_and_stop(path: Path) -> None:
    if multiprocessing.parent_process() is None:
        raise RuntimeError("Only run this in the disposable child process.")
    app = app_for(path, 1, can_save=True)

    async def drop_reply(scope, receive, send):
        async def cut(message):
            if message["type"] == "http.response.start" and message["status"] == 202:
                os._exit(42)  # Child only. The queue committed, the caller saw no receipt.
            await send(message)

        await app(scope, receive, cut)

    async def submit():
        async with client(drop_reply) as api:
            await api.post(URL, json=BATCHES[1])

    asyncio.run(submit())


class Recovery(unittest.TestCase):
    def test_recover_by_owner_without_a_second_post(self) -> None:
        """Recover invoice count 2, leave the other March pending and deny a third user."""
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "jobs.sqlite"
            Jobs(path).init()
            asyncio.run(self.recover(path))

    async def recover(self, path: Path) -> None:
        # An older job has the same ID but belongs to someone else.
        async with client(app_for(path, 2, can_save=True)) as other:
            self.assertEqual((await other.post(URL, json=BATCHES[2])).status_code, 202)

        ctx = multiprocessing.get_context("spawn")
        child = ctx.Process(target=_submit_and_stop, args=(path,))
        child.start()
        await asyncio.to_thread(child.join, 15)
        if child.is_alive():
            child.kill()
            child.join()
            self.fail("The submitting process did not stop")
        code = child.exitcode
        child.close()
        self.assertEqual(code, 42)

        # Reopen with read-only sessions. A retrying POST could hide a lost job.
        async with client(app_for(path, 3)) as stranger:
            self.assertEqual((await stranger.get(URL)).status_code, 404)
        async with client(app_for(path, 1)) as api:
            pending = (await api.get(URL)).raise_for_status().json()
            self.assertEqual(pending, {
                "id": "march", "state": "pending", "revision": Jobs(path).revision,
                "inputSha256": hashlib.sha256(encode(BATCHES[1]).encode()).hexdigest(),
            })

        # A different process from the submitter picks up just this owner's job.
        self.assertTrue(Jobs(path).work_request(1, "march"))
        async with client(app_for(path, 1)) as api:
            done = (await api.get(URL)).raise_for_status().json()
            self.assertEqual(done, {
                **pending, "state": "succeeded", "result": {"minimumInvoices": 2},
            })
        self.assertFalse(Jobs(path).work_request(1, "march"))
        async with client(app_for(path, 2)) as other:
            untouched = (await other.get(URL)).raise_for_status().json()
            self.assertEqual(untouched["state"], "pending")
            self.assertNotIn("result", untouched)


if __name__ == "__main__":
    unittest.main(verbosity=2)
