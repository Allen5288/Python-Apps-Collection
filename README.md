# Python Apps Collection

> **Live Interactive Showcase:** [allen5288.github.io/Python-Apps-Collection](https://allen5288.github.io/Python-Apps-Collection/) · **Main Portfolio:** [allen5288.github.io](https://allen5288.github.io/) · **Cloud Run Gateway:** [`showcase-backend/`](./showcase-backend/)

A comprehensive collection of Python applications, tools, and projects demonstrating various technologies, frameworks, and domains.

## 📁 Project Structure

This repository contains multiple Python applications organized in separate folders:

### 01 - Py-MySQL-PowerBI-BankingDomain-AnalyticsProject

A comprehensive analytics project focusing on the banking domain, integrating:

- **Python** for data processing and analysis
- **MySQL** for database management
- **Power BI** for data visualization and reporting
- Banking domain-specific analytics and insights

### 02 - Medical AI Assistant

Retrieval-augmented medical Q&A client/server pipeline (live demo on [AI-Apps-Collection Showcase](https://allen5288.github.io/AI-Apps-Collection/#project/medical-rag)).

### 03 - FastAPI Basic Structure Project

Layered FastAPI template separating API v1 routers, Pydantic schemas, business services, SQLAlchemy models, Alembic migrations, and Docker Compose.

### 04 - FastApi-Guide (`awesome-project`, modules `00`–`66`)

67 runnable FastAPI sub-applications covering query/path validation, OAuth2 JWT, SQLModel, SSE, WebSockets, token-bucket rate limiting (`27`), HMAC webhooks (`35`), async `202` tasks (`36`), streaming CSV (`37`), `X-Request-Id` JSON logs (`38`), ETag `304` caching (`39`), idempotency keys for safe POST retries (`40`), health / readiness probes (`41`), request body size limits with JSON 413 (`42`), streaming responses with NDJSON, generator cleanup on disconnect, and backpressure notes (`43`), gzip response compression with minimum-size and already-compressed skip rules (`44`), security response headers (HSTS, CSP, frame options) with per-route exemptions (`45`), RFC 7807 problem-details error responses (`application/problem+json`, extension members, leak-free 500s) (`46`), request timeouts and cancellation (deadline middleware, remaining-budget propagation, shielded critical sections, client-disconnect polling) (`47`), downstream retries with exponential backoff and full jitter (retryable vs non-retryable errors, `Retry-After`, attempt + elapsed budgets) (`48`), a circuit breaker for a downstream that is plainly down (closed / open / half-open, fail-fast 503 + `Retry-After`, single probe, degraded fallback) (`49`), bulkheads (per-dependency concurrency limits with a bounded queue, queue timeout, and 503 load shedding so one slow dependency cannot starve the rest) (`50`), hedged requests (a second attempt raced after a p95-style delay, first success wins, losers cancelled, writes hedged only with an idempotency key) (`51`), request coalescing (concurrent duplicates for one key share a single in-flight computation and its result or exception, tenant-scoped keys, shielded waiters, waiter cap with 503 shedding, nothing cached after completion) (`52`), adaptive concurrency limits (a bulkhead-style limit that grows and shrinks from observed latency — gradient against an ageing min-RTT baseline, EWMA smoothing, floor/ceiling clamps, multiplicative decrease on failure, bounded queue with 503 shedding, so the limit follows downstream capacity as it drifts) (`53`), deadline-aware admission (only start work that can finish inside the caller's remaining budget — `X-Request-Budget-Ms` capped server-side, arrival arithmetic over queue-wait waves and an EWMA service estimate, early 503 + `Retry-After` for doomed work, queued callers dropped at their latest useful start or on slot handover instead of run late, remaining budget propagated downstream) (`54`), and priority lanes with a starvation guard (interactive / standard / batch lanes sharing one bulkhead — reserved interactive slots with optional borrowing of an idle reserve, weighted queue order with ageing so low lanes are delayed not starved, per-lane queue caps and maximum-wait shedding with lane-shaped 503 + `Retry-After`, per-lane metrics) (`55`), and load shedding by tenant (per-tenant fair shares of one bulkhead — weighted shares, queue order by normalised service score so a noisy tenant is shed against its own share instead of crowding out everyone else, borrowing idle capacity past fair share with an optional hard cap, lanes inside each tenant's share, 429 for a tenant over its own share vs 503 for global saturation, capped tenant table with an overflow bucket, per-tenant metrics) (`56`), graceful degradation (a fidelity ladder — full, reduced, partial, stale inside a stated bound, then an honest 503 floor — so overload and optional-section failures serve a cheaper, labelled answer instead of an error, core data is never fabricated, degraded pages never poison the snapshot cache, and callers may refuse a degraded answer with `require=fresh`), and backpressure (a bounded job queue that tells producers to slow down instead of buffering without limit — full-queue 503 with `Retry-After` computed from the observed drain rate, an `X-Backpressure` hint on accepted responses too, bounded waiting producers, client helpers that honour the signal with jitter and bounded attempts, `job_id` deduplication, and depth / oldest-queued-age / queue-wait metrics) (`58`), and graceful shutdown and draining (readiness flips to 503 first while liveness stays 200, a propagation window still accepts work routed before the flip, then new work is refused with 503 + `Retry-After` + `Connection: close`; in-flight requests plus queued and running jobs drain inside a stated bound nested inside the platform grace period, what cannot drain is dropped or cancelled with counts, a second signal forces the stop, and the outcome is recorded clean / timeout / forced) (`59`), and feature flags and kill switches (flags defined in code with a safe default and unknown flags failing closed, deterministic percentage rollout by stable hashing so the same subject always gets the same answer and widening only adds subjects, stated precedence with the kill switch above the allowlist, a reason on every decision, strict env config with atomic reload and a generation counter, and stale-flag detection so flags are deleted after rollout), and metrics and tracing basics (RED metrics per route template — rolling-window rate, 5xx error ratio, cumulative-bucket latency histogram with stated bounds and bucket-interpolated quantile estimates — a cardinality guard with an overflow series so label values cannot explode the series count, W3C `traceparent` propagation with server/child spans and deterministic head sampling, Prometheus text exposition at `/metrics`, and the scrape/health endpoints excluded from their own metrics) (`61`), structured audit events (append-only actor/action/resource/outcome trail recording denied and failed attempts too, tamper-evident SHA-256 hash chaining over canonical JSON with first-broken-seq verification, redaction of secrets and personal data before hashing, changed-fields-only before/after diffs, fail-closed writes when the store is down, event-id deduplication for retries, retention as export-then-prune with a checkpoint hash and legal hold, and reads/exports of the trail audited themselves) (`62`), and configuration and secrets (one typed settings object parsed once from `APP_*` env vars with fail-fast validation listing every problem, production refusing missing/weak secrets, debug mode, wildcard CORS and unknown-variable typos while dev runs on labelled placeholders, secrets from the environment or mounted secret files with per-field provenance, a placeholders-only `.env.example` with the real environment winning over `.env`, redaction by construction via `SecretStr` plus a metadata-only effective-config dump and log scrubbing, key rotation with a stated overlap window where previous-slot use is counted and flagged before expiry or retirement, and atomic config reload that leaves the old config live when the new one is invalid) (`63`), and database migrations and schema evolution (versioned migrations recorded with checksums so re-running is idempotent and editing an applied migration is refused, each step committing with its bookkeeping row in one transaction, a single-row migrator lock with owner and expiry so two replicas cannot race and a crashed migrator cannot wedge future deploys, expand/backfill/contract column rename with dual-write and dual-read during the window and the contract step refusing until the backfill verifies clean, bounded idempotent resumable backfill batches with missing/mismatched verification, a dry-run plan naming data-losing steps, honest rollback where irreversible down steps need explicit `allow_data_loss=True`, and readiness at 503 while the schema is behind), and transactions and isolation (a transfer as one atomic debit + credit + ledger-entries transaction in integer cents with a forced-failure rollback proof and a client `transfer_id` that replays instead of double-applying, lost-update fixes — atomic increments, optimistic locking with a `version` column and 409 on a stale save, pessimistic `BEGIN IMMEDIATE` / `SELECT ... FOR UPDATE` — isolation levels as allowed anomalies (dirty / non-repeatable / phantom / write skew) with the SQLite mapping stated, deadlock prevention by sorted-id lock ordering plus bounded whole-transaction retry for serialization and lock errors only, and savepoints so a batch commits its good items while bad ones roll back alone) (`65`), and indexes and query plans (a seeded shop starting with no secondary indexes so every query shape scans, a six-index catalogue applied by name — composite covering indexes with equality before sort and the `id DESC` tiebreaker, leftmost-prefix limits, covering broken by a wide column, a partial open-orders index, a unique `lower(email)` expression index — `EXPLAIN` plans with parsed scan/search/covering/sort flags, selectivity and `ANALYZE` statistics, isolated scan-vs-search and write-cost experiments, and the N+1 shape counted at `1 + N` versus 2-query batch loading versus a 1-query join with identical results) (`66`).

### Showcase Cloud Run Gateway ([`showcase-backend/`](./showcase-backend/))

Mounts all FastAPI Guide modules under `/guide/<NN>` with CORS and `/api/banking-summary` for scale-to-zero deployment in `us-central1`.

## 🚀 Getting Started

Each project in this collection has its own setup requirements. Navigate to the specific project folder for detailed instructions.

### Prerequisites

- Python 3.7 or higher
- pip (Python package installer)
- Additional requirements vary by project (see individual project READMEs)

### Installation

1. Clone this repository:

   ```bash
   git clone https://github.com/Allen5288/Python-Apps-Collection.git
   cd Python-Apps-Collection
   ```

2. Navigate to the specific project you want to work with:

   ```bash
   cd "01 - Py-MySQL-PowerBI-BankingDomain-AnalyticsProject"
   ```

3. Follow the setup instructions in the project's README file.

## 📊 Technologies Used

This collection showcases various Python technologies and integrations:

- **Data Analysis**: pandas, numpy, matplotlib, seaborn
- **Database Integration**: MySQL, SQLAlchemy, pymysql
- **Business Intelligence**: Power BI integration
- **Web Development**: Flask, Django (in applicable projects)
- **Data Visualization**: Plotly, matplotlib, seaborn
- **Machine Learning**: scikit-learn, TensorFlow (in applicable projects)

## 🔧 Project Categories

- **Analytics & BI**: Data analysis and business intelligence projects
- **Database Integration**: Projects demonstrating database connectivity and operations
- **Visualization**: Data visualization and reporting tools
- **Domain-Specific**: Industry-focused applications (Banking, Finance, etc.)

## 📈 Future Projects

This collection will be continuously updated with new Python applications covering:

- Web applications
- API development
- Machine learning projects
- Automation tools
- Data pipeline projects

## 🤝 Contributing

Contributions are welcome! Please feel free to:

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Submit a pull request

## 📝 License

This project is open source and available under the [MIT License](LICENSE).

## 📞 Contact

For questions or suggestions, please open an issue in this repository.

---

⭐ **Star this repository if you find it helpful!**
