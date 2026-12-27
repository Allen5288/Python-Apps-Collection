# FastAPI hands-on examples

One runnable file per topic, in learning order. Every file starts with a docstring that
says what the topic is, how to run it, and which URLs / curl commands to try.
Code comments explain each line that matters.

```bash
uv sync                          # install deps (fastapi[standard], pyjwt, pwdlib, sqlmodel, pytest)

fastapi dev                      # ALL examples at once (main.py hub) -> http://127.0.0.1:8000/
                                 #   each example lives under its number: /00/docs, /01/docs, ... /26/docs

fastapi dev 00_basics.py         # or ONE example on its own -> http://127.0.0.1:8000/docs
fastapi dev 18_bigger_app/main.py
uv run pytest 25_testing -v
uv run python 26_debugging.py
```

`main.py` mounts every numbered example as a sub-application under `/NN`, so one server
serves all of them and each keeps its own middleware, error handlers, and docs page.
The index page at `/` links to every example's docs.

| # | File | Topic |
|---|------|-------|
| 00 | `00_basics.py` | App, path params, route order, Enum, query params, request body |
| 01 | `01_query_validation.py` | `Query()` + `Annotated`: min/max length, pattern, lists, alias, deprecated, AfterValidator |
| 02 | `02_path_validation.py` | `Path()`: gt / ge / lt / le, string constraints |
| 03 | `03_query_param_models.py` | Query params as a Pydantic model, `Field`, `Literal`, `extra="forbid"` |
| 04 | `04_body.py` | Multiple body params, `Body()`, `embed`, `Field`, nested models, list / dict bodies |
| 05 | `05_request_examples.py` | Example data: `model_config`, `Field(examples=)`, `Body(examples=)`, `openapi_examples` |
| 06 | `06_cookie_header.py` | `Cookie()`, `Header()`, cookie model, header model, setting cookies on the response |
| 07 | `07_response_status.py` | `status_code=`, `fastapi.status`, return types vs `response_model`, exclude_unset, dynamic status |
| 08 | `08_form_data.py` | `Form()`, form models, forbid extra fields |
| 09 | `09_files.py` | `File()` bytes, `UploadFile`, multiple files, files + form, chunked save |
| 10 | `10_error_handling.py` | `HTTPException`, error headers, custom exception classes, overriding default handlers |
| 11 | `11_path_operation_config.py` | tags, summary, description, deprecated, operation_id, `responses=`, hiding routes, tag order |
| 12 | `12_jsonable_encoder.py` | `jsonable_encoder` for datetime / UUID / Decimal / sets / models |
| 13 | `13_dependencies.py` | `Depends`, dataclass deps, sub-deps, decorator deps, global deps, `yield` deps + scope |
| 14 | `14_security_jwt.py` | OAuth2 password flow, Bearer JWT, `get_current_user`, active-user and admin checks |
| 15 | `15_middleware.py` | `@app.middleware("http")`, request id, short-circuit, `GZipMiddleware` |
| 16 | `16_cors.py` | `CORSMiddleware` options, preflight, a browser demo page |
| 17 | `17_sql_database.py` | SQLModel + SQLite: table / public / create / update models, session dep, CRUD, lifespan |
| 18 | `18_bigger_app/` | `APIRouter` in multiple files, router-level prefix/tags/deps, `include_router` options |
| 19 | `19_stream_json_lines.py` | Stream JSON Lines with `AsyncIterable[Model]` and `yield` |
| 20 | `20_sse.py` | Server-Sent Events: `EventSourceResponse`, `ServerSentEvent`, ids, retry, browser client |
| 21 | `21_background_tasks.py` | `BackgroundTasks` from endpoints and dependencies, sync vs async tasks |
| 22 | `22_metadata_docs.py` | Title / version / contact / license, tag metadata, moving `/docs` `/redoc` `/openapi.json` |
| 23 | `23_frontend.py` | Serve a built SPA with `app.frontend()` and `router.frontend()` |
| 24 | `24_static_files.py` | `StaticFiles` mount, `url_for`, `FileResponse` downloads |
| 25 | `25_testing/` | pytest + `TestClient`: headers, JSON, parametrize, fixtures, `dependency_overrides`, async client |
| 26 | `26_debugging.py` | `uvicorn.run` under `__main__`, VS Code / PyCharm launch configs, logging |
| 27 | `27_rate_limiting.py` | Token-bucket rate limiting, 5 req / 10s per client, 429 with `Retry-After` |
| 28 | `28_websockets.py` | WebSockets: rooms, broadcast, `ConnectionManager`, disconnect cleanup, `TestClient` websocket test |
| 29 | `29_lifespan.py` | Lifespan events: startup/shutdown with `@asynccontextmanager`, `lifespan.state`, testing with `TestClient` |
| 30 | `30_dependency_caching.py` | Dependency caching: `use_cache=False`, fresh values vs shared sessions |
| 31 | `31_pagination.py` | Offset pagination: `skip` / `limit` with `Query` bounds, total + `has_more` envelope, 404 for a missing item |
| 32 | `32_async_sync.py` | Async vs sync endpoints: `def` in the threadpool, `async def` on the event loop, `run_in_threadpool` for blocking calls |
| 33 | `33_api_versioning.py` | API versioning: /v1 and /v2 mounts, one shared store, Deprecation + Sunset headers on v1, v1 POST 410 Gone |
| 34 | `34_api_route_timing.py` | Custom APIRoute: per-request timing header + slow-request logging |
| 35 | `35_webhook_signatures.py` | Webhook signatures:  HMAC-SHA256 over the raw body, `compare_digest`, timestamp replay window, 401 / 400 / 422 |
| 36 | `36_background_tasks_register.py` | Background tasks, the production pattern: 202 + task id, pollable status, task records its own failure, welcome email + audit log |
| 37 | `37_stream_csv_export.py` | Streaming a CSV export with `StreamingResponse`: row-by-row generation, flat memory, `Content-Disposition` download, validate before you stream, chunked-text demo |
| 38 | `38_request_id_logging.py` | Request id + structured JSON logging middleware: `X-Request-Id` echoed back, `uuid4` when absent, one JSON line per request (method, path, status, duration_ms), per-request logger via `contextvar` |
| 39 | `39_response_caching.py` | ETag + conditional requests: strong ETags from a content hash, If-None-Match -> 304, Cache-Control max-age, version counter invalidates on write |
| 40 | `40_idempotency_keys.py` | Idempotency keys: safe POST retries, `Idempotency-Key` + payload fingerprint, replay vs 409 Conflict, 24h TTL |
| 41 | `41_health_readiness_probes.py` | Health and readiness probes: `/healthz` liveness (cheap, no I/O) vs `/readyz` readiness (per-dependency checks, concurrent, each with its own timeout), 200 vs 503, `/health` and `/ready` aliases |
| 42 | `42_request_body_size_limits.py` | Request body size limits: pure-ASGI middleware caps bodies at 1 MiB (config via `MAX_BODY_BYTES`), `Content-Length` fast path + counted streaming path, JSON 413, per-route caps (64 KiB hash-while-reading stream, 1 KiB small note) |
| 43 | `43_streaming_responses.py` | Streaming responses: NDJSON event stream with `StreamingResponse`, slow-generator cleanup on disconnect (`is_disconnected()` poll + `finally`, `CancelledError` path), file-download stream with `Content-Disposition`, max-items guard + backpressure notes |
| 44 | `44_gzip_compression.py` | Gzip compression: `GZipMiddleware`, `minimum_size` (500 here, 1000 default), when it helps (big text/JSON) vs hurts (small responses, already-compressed bodies, high-entropy binary), pre-compressed responses are skipped (no double gzip), streams are compressed chunk by chunk with no size check, `Vary: Accept-Encoding`, client check with `curl --compressed` |
| 45 | `45_security_response_headers.py` | Security response headers: HSTS, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, CSP, `Referrer-Policy`, `Permissions-Policy` in one middleware (endpoint-set headers win via `setdefault`), per-route exemptions — `/health` minimal, `/embed` framable by one partner origin only, `/docs` exempt from CSP/frame options — and the mounted-app `root_path` trap that breaks exemptions under the hub |
| 46 | `46_problem_details.py` | RFC 7807 problem-details errors: one `application/problem+json` shape (`type` / `title` / `status` / `detail` / `instance`) for domain, validation, framework and unexpected errors, extension members (`errors`, `available`/`requested`, `trace_id`), validation mapping that never echoes submitted input, 405 keeps `Allow`, and a 500 handler that logs everything and leaks nothing |
| 47 | `47_timeouts_cancellation.py` | Request timeouts and cancellation: pure-ASGI deadline middleware (`asyncio.timeout`, monotonic budget stamped in scope, remaining-budget propagation to downstream calls), 504 `request_deadline_exceeded` vs `downstream_timeout`, cooperative `CancelledError` cleanup that must re-raise, `asyncio.shield` for critical sections, mid-stream deadlines truncate instead of 504, client-disconnect polling, health-check exemption that survives the hub mount |
| 48 | `48_retries_backoff_jitter.py` | Downstream retries with exponential backoff and jitter: retryable (408/429/5xx, network, timeout) vs non-retryable (4xx) errors, idempotency gate, full jitter `random(0, cap)` against thundering herds, `Retry-After` honoured over jitter, two budgets (max attempts + max elapsed, checked before sleeping), retry amplification, deterministic flaky-downstream stub with injectable sleep/rand/clock |
| 49 | `49_circuit_breaker.py` | Circuit breaker for a downstream that is plainly down: closed / open / half-open states, consecutive-failure threshold (only 408/429/5xx + network/timeout count, client 4xx never trips it), fail-fast 503 with `Retry-After` from the remaining reset timeout, single half-open probe (success closes, failure re-opens for a full timeout), degraded fallback served only while open, injectable clock |
| 50 | `50_bulkheads.py` | Bulkheads: per-dependency concurrency limits (reports 2 slots vs inventory 4, separate compartments so one slow dependency cannot starve the rest), bounded FIFO queue with a queue timeout, fast 503 + `Retry-After` load shedding when the queue is full or the wait expires, cancellation-safe slot transfer (no leaked or stolen slots), Little's-law sizing notes |
| 51 | `51_hedged_requests.py` | Hedged requests: race a second attempt after a p95-style hedge delay instead of waiting out a slow first attempt, first success wins and losers are cancelled and awaited, fast failure starts the next attempt immediately, all-attempts-failed surfaces every error, extra-load budgeting and hedge win-rate tuning, writes hedged only with an `Idempotency-Key` |
| 52 | `52_request_coalescing.py` | Request coalescing (single-flight): concurrent duplicate calls for one key share a single in-flight computation and its result or exception, per-key locking so unrelated keys never serialise, key must carry caller scope (tenant + symbol) or results leak across tenants, shielded waiters with per-waiter timeouts, reference-counted cancellation when the last waiter leaves, waiter cap sheds with 503 + `Retry-After`, flight dropped on completion so nothing is cached |
| 53 | `53_adaptive_concurrency_limits.py` | Adaptive concurrency limits: a bulkhead-style limit that grows and shrinks from observed latency instead of a hand-tuned number — gradient (`min_rtt / current_rtt`) against an ageing min-RTT baseline, EWMA smoothing, sqrt queue allowance scaled by the gradient, floor/ceiling clamps, multiplicative decrease on failure without poisoning the baseline, bounded FIFO queue with 503 shedding, capacity-drift demo |
| 54 | `54_deadline_aware_admission.py` | Deadline-aware admission: only start work that can finish inside the caller's remaining budget (`X-Request-Budget-Ms` header, server-capped, default when absent) — arrival arithmetic (queue-wait waves + EWMA service estimate + safety margin vs remaining budget) rejects doomed work early with 503 + `Retry-After` before the downstream is touched, queued callers wait only until their latest useful start and are re-checked on slot handover so expired work is dropped instead of run, remaining budget minus margin is propagated downstream, in-flight overruns are cancelled at the deadline (504), rejections counted by reason |
| 55 | `55_priority_lanes.py` | Priority lanes with a starvation guard: interactive / standard / batch lanes (weights 4/2/1, `X-Priority-Lane` header as a demo stand-in for server-side classification) sharing one bulkhead — reserved interactive slots so a batch flood cannot take every slot (optional borrowing of an idle reserve, never pre-empting running work), weighted queue order with ageing (`weight + waited / ageing_interval`) so a batch waiter is promoted past fresh interactive work within a stated bound, per-lane queue caps (interactive shallow and fail-fast, batch deep and deferrable) and a maximum queue wait shed honestly with lane-shaped 503 + `Retry-After`, per-lane metrics (admitted / shed by reason / promotions / borrowed reserve / queue wait) |
| 56 | `56_tenant_load_shedding.py` | Load shedding by tenant: per-tenant fair shares of one bulkhead (weights, `X-Tenant-Id` header as a demo stand-in for credential-derived identity, shared anonymous tenant, malformed id is a 400) — queue order by normalised service score `(completed + in_flight) / weight` so short calls cannot starve a waiting tenant, bounded one-unit rejoin credit after a real absence, borrowing idle capacity past fair share (optional hard per-tenant cap for strict isolation, never pre-empting running work), module 55's lanes with ageing inside each tenant's share, per-tenant queue cap shed as 429 against the tenant's own share vs global queue cap / wait bound shed as 503, capped tracked-tenant table with idle eviction and an overflow bucket so minting ids cannot mint capacity, per-tenant metrics (weight / fair share / score / admitted / shed by reason / borrowed / queue wait) |
| 57 | `57_graceful_degradation.py` | Graceful degradation: a fidelity ladder for a product page assembled from core (name/price/stock, essential) plus optional reviews/recommendations/delivery sections — full, reduced (reviews as count+average, recommendations truncated), partial (optional sections omitted and named), stale (last complete snapshot inside a stated `max_stale_seconds` bound, age labelled, no downstream called), then an honest 503 floor with `Retry-After` and no fabricated core data; pressure thresholds on requests in flight walk the ladder down, optional-section failure/timeout degrades only that section, core failure falls back to stale or the floor, `require=fresh` lets a caller refuse a degraded answer, only full pages are cached so partial/reduced pages never poison the snapshot and a stale serve never refreshes its age, capped LRU snapshot cache, `X-Degradation` header + degradation block on every response, per-level/per-reason metrics |
| 58 | `58_backpressure.py` | Backpressure: a bounded job queue (`asyncio.Queue`, fixed worker pool) that pushes pressure back to producers instead of buffering without limit — `mode=reject` answers a full queue at once with 503, `mode=wait` blocks the producer for a stated bound and the waiting producers are capped too, so no buffer in the chain is unbounded; `Retry-After` computed from queue depth and the observed drain rate (EWMA service time) rather than a constant, `X-Backpressure` hint (`ok` / `rising` / `high` / `full`) plus depth/capacity/estimated-drain headers on 202 and 503 alike so producers slow down before rejection, client helpers that honour `Retry-After` as a floor plus jitter, pause proactively on a `high`/`full` hint, and give up after bounded attempts and elapsed time, client-supplied `job_id` deduplication so a retried submit never enqueues twice (a rejected id is not recorded), queue depth / oldest queued age / queue-wait avg-max-p95 / drain-rate metrics, and when backpressure fits vs load shedding (56) vs graceful degradation (57) |
| 59 | `59_graceful_shutdown.py` | Graceful shutdown and draining: readiness (`/health/ready`) flips to 503 the moment shutdown begins while liveness (`/health/live`) stays 200 through the whole drain, a stated readiness-propagation window still accepts work routed before the flip was visible (counted separately), then new jobs and requests are refused loudly with 503 + `Retry-After` + `X-Shutdown-Phase` + `Connection: close` while health/stats/job-status reads stay available; in-flight requests, running jobs and queued jobs all count as pending and drain inside a stated `drain_timeout_seconds` bound (queued work keeps being picked up), budget arithmetic nests propagation + drain + cleanup inside the platform grace period, a timeout drops queued jobs and cancels running ones with per-job status and counts (in-flight requests counted, never claimed finished), a second signal forces the stop instead of hanging, outcome recorded as clean / timeout / forced with pending-at-shutdown vs completed-during-shutdown, bounded event log, signal-handler helper not installed on import so the hub mount stays safe |
| 60 | `60_feature_flags.py` | Feature flags and kill switches: flags defined in code with owner, description and a safe default (unknown flag fails closed and is counted, never a 500), deterministic percentage rollout by stable sha256 bucketing of flag + subject (same subject, same answer on every replica; widening only adds subjects; anonymous subjects get the default, not a coin flip; never the salted built-in `hash()`), stated precedence — global kill switch, flag kill switch, blocklist, allowlist, rollout, default — so a kill switch beats a stale allowlist, every decision carries its reason (`kill_switch` / `blocklisted` / `allowlisted` / `rollout_in` / `rollout_out` / `default`) in headers and stats, strict env config (`FEATURE_FLAGS_JSON`, `FLAG_<NAME>=on|off|kill|NN%`) that raises on a typo instead of being ignored, atomic reload (whole set validated before swap, generation counter, per-flag source code/env/runtime), audit log of flips with a required reason, and stale-flag detection in `/stats` (past review date, 100% rollout, long-engaged kill switch, never evaluated) so flags get deleted after rollout instead of becoming permanent |

> 2026-12-27 — #60 feature flags and kill switches added. Next: metrics and tracing basics — modules 47–60 harden the service and give it runtime control; now make it observable (RED metrics per route, latency histograms with stated buckets, a cardinality guard so label values cannot explode the series count, trace/span ids propagated downstream, and a `/metrics` exposition endpoint).

**Try this after 59.** What if the API saves a report request and the
process dies before the client gets a 202? [Recover the report](recover_after_shutdown.py)
using the original owner and request ID. Another user has an older request
with the same ID. The test checks that it stays pending.

Review the dependencies at the top of the script, then run
`uv run --script recover_after_shutdown.py`. It installs HTTPX and the
Primitive example worker in an isolated environment. Only a temporary
SQLite database is used. The hub doesn't load this file.

Generated at runtime and ignored by git: `database.db` (17), `log.txt` (21), `.uploads/` (09).
