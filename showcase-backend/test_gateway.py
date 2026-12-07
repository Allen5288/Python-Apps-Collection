"""Integration tests for Python-Apps-Collection showcase gateway."""

import hashlib
import hmac
import json
import subprocess
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from importlib import import_module

gateway = import_module("showcase-backend.app")


def test_health_catalog_and_banking_summary():
    gateway._reset_guardrails()
    with TestClient(gateway.app) as client:
        r = client.get("/health", headers={"Origin": "https://allen5288.github.io"})
        assert r.status_code == 200
        assert r.headers.get("access-control-allow-origin") == "https://allen5288.github.io"
        assert r.headers.get("x-content-type-options") == "nosniff"
        assert r.headers.get("x-frame-options") == "DENY"
        health_json = r.json()
        assert health_json["mounted_examples"] == 9
        assert health_json["skipped_examples"] == 0

        cat = client.get("/api/catalog").json()
        mounted_nums = {m["number"] for m in cat["mounted"]}
        assert mounted_nums == {"27", "31", "33", "35", "36", "37", "38", "39", "40"}
        assert len(cat["local_only"]) > 0
        assert cat["skipped"] == []

        bank = client.get("/api/banking-summary").json()
        assert bank["total_clients"] == 3000
        assert bank["total_deposits"] > 1_000_000_000


def test_rate_limit_etag_webhook_csv_and_idempotency():
    gateway._reset_guardrails()
    with TestClient(gateway.app) as client:
        # 27 rate limiter: 5 requests ok, 6th returns 429
        statuses = [client.get("/guide/27/limited").status_code for _ in range(6)]
        assert 200 in statuses
        assert 429 in statuses

        # 39 response caching: ETag -> 304 Not Modified
        first = client.get("/guide/39/items")
        assert first.status_code == 200
        etag = first.headers["etag"]
        second = client.get("/guide/39/items", headers={"If-None-Match": etag})
        assert second.status_code == 304

        # 35 webhook signature verification
        body = json.dumps({"event": "order.created", "order_id": "ORD-42"}).encode()
        sig = "sha256=" + hmac.new(b"dev-secret-change-me", body, hashlib.sha256).hexdigest()
        ok_hook = client.post(
            "/guide/35/webhooks/orders",
            content=body,
            headers={"X-Signature": sig, "X-Timestamp": str(int(time.time())), "Content-Type": "application/json"},
        )
        assert ok_hook.status_code == 200

        # 37 CSV streaming
        csv_resp = client.get("/guide/37/export/orders.csv")
        assert csv_resp.status_code == 200
        assert "text/csv" in csv_resp.headers["content-type"]

        # 38 request-id middleware
        rid_resp = client.get("/guide/38/items", headers={"X-Request-Id": "showcase-trace-123"})
        assert rid_resp.status_code == 200
        assert rid_resp.headers.get("x-request-id") == "showcase-trace-123"

        # 40 idempotency keys: safe retry replay & 409 mismatch
        idem_key = f"showcase-key-{int(time.time() * 1000)}"
        payload = {"item": "Stoneware Mug", "quantity": 1, "price_cents": 2400}
        first_order = client.post(
            "/guide/40/orders",
            json=payload,
            headers={"Idempotency-Key": idem_key, "Origin": "https://allen5288.github.io"},
        )
        assert first_order.status_code == 201
        replay_order = client.post(
            "/guide/40/orders",
            json=payload,
            headers={"Idempotency-Key": idem_key, "Origin": "https://allen5288.github.io"},
        )
        assert replay_order.status_code == 201
        assert replay_order.headers.get("idempotency-replayed") == "true"
        assert replay_order.json()["id"] == first_order.json()["id"]

        conflict = client.post(
            "/guide/40/orders",
            json={"item": "Different Item", "quantity": 2, "price_cents": 9900},
            headers={"Idempotency-Key": idem_key},
        )
        assert conflict.status_code == 409


def test_production_import_without_pytest_mounts_all_modules():
    script = (
        "import importlib.abc, sys\n"
        "class _BlockPytest(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'pytest' or fullname.startswith('pytest.'):\n"
        "            raise ImportError('simulated production image without pytest')\n"
        "sys.meta_path.insert(0, _BlockPytest())\n"
        "sys.modules.pop('pytest', None)\n"
        "sys.path.insert(0, '.')\n"
        "from importlib import import_module\n"
        "gw = import_module('showcase-backend.app')\n"
        "assert len(gw.EXAMPLES) == 9, f'Expected 9 examples, got {len(gw.EXAMPLES)}: {gw.SKIPPED}'\n"
        "assert len(gw.SKIPPED) == 0, f'Skipped in prod simulation: {gw.SKIPPED}'\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr + res.stdout


def test_dangerous_modules_blocked_and_resource_guardrails(monkeypatch):
    gateway._reset_guardrails()
    with TestClient(gateway.app) as client:
        # Non-allowlisted dangerous modules return 404
        for blocked_path in (
            "/guide/09/uploadfile/",
            "/guide/17/heroes/",
            "/guide/28/ws",
            "/guide/32/bad-blocking",
        ):
            assert client.get(blocked_path).status_code == 404

        # CSV export row bomb protection (>500 rejected, <=500 allowed)
        assert client.get("/guide/37/export/big.csv?rows=50000").status_code == 400
        assert client.get("/guide/37/export/big.csv?rows=10").status_code == 200

        # Oversized body -> 413 with CORS & security headers
        big = client.post(
            "/guide/36/register",
            content=b"{" + b'"x":"' + (b"a" * 40000) + b'"}',
            headers={"Origin": "https://allen5288.github.io", "Content-Type": "application/json"},
        )
        assert big.status_code == 413
        assert big.headers.get("access-control-allow-origin") == "https://allen5288.github.io"
        assert big.headers.get("x-content-type-options") == "nosniff"

        # Gateway rate limit cannot be bypassed via spoofed leftmost X-Forwarded-For
        gateway._reset_guardrails()
        monkeypatch.setattr(gateway, "RATE_LIMIT_PER_IP_MAX", 3)
        for i in range(3):
            ok = client.get(
                "/api/catalog",
                headers={"X-Forwarded-For": f"1.1.1.{i}, 198.51.100.8", "Origin": "https://allen5288.github.io"},
            )
            assert ok.status_code == 200

        rl = client.get(
            "/api/catalog",
            headers={"X-Forwarded-For": "9.9.9.9, 198.51.100.8", "Origin": "https://allen5288.github.io"},
        )
        assert rl.status_code == 429
        assert rl.headers.get("retry-after") == "60"
        assert rl.headers.get("access-control-allow-origin") == "https://allen5288.github.io"
        assert rl.headers.get("x-content-type-options") == "nosniff"
