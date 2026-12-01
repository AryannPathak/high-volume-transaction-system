# High-Volume Financial Transaction Management System

Academic prototype (D. Y. Patil Agriculture & Technical University, Talsande — CSE (AI & ML), 2026-27).
Implements the synopsis: authenticated simulated fund transfers on a **double-entry ledger**, **idempotent** retries,
**transactional outbox → Apache Kafka** background processing, audit trail, reconciliation, an admin dashboard,
synthetic-data load tests and a container-based demo.

It also includes a **shop** (catalogue, cart, checkout, orders, refunds, admin product management) whose payments go
through the same ledger. Checkout reserves stock and takes payment in **one database transaction**, so a customer is
never charged without stock and stock is never lost without payment, and the last unit can never be sold twice.

It is also an **AI-enabled** system: five machine-learning modules (fraud detection, product recommendations, demand
forecasting, spending insights and an NLP assistant) are built in. See `docs/AI_REPORT.md` for algorithms, evaluation
and viva questions.

> **Simulated balances only.** No live banking network, no real customer funds, one currency (INR).

## Architecture

```
Browser (HTML/CSS/JS) ──HTTPS──► FastAPI API ──► PostgreSQL
                                   │               ├─ accounts / transfers / ledger_entries
                                   │               ├─ outbox_events  (written in the SAME transaction)
                                   │               └─ audit_log, processed_events, dead_letters, daily_stats
                                   ▼
                       /metrics ──► Prometheus ──► Grafana

outbox publisher ──► Kafka topic ledger.events ──► worker (idempotent consumer)
   (polls outbox)                                    ├─ posts async ("accepted") transfers
                                                     └─ updates reporting read model
```

| Synopsis requirement | Where |
|---|---|
| Fixed-precision money | `Numeric(18,2)` + `Decimal` everywhere (`app/models.py`) |
| Atomic debit+credit, concurrency control | `ledger._post`: one DB transaction, `SELECT … FOR UPDATE` in fixed id order |
| Idempotency keys, no duplicate postings | `Idempotency-Key` header + unique `(requester, key)`; racing duplicates handled via `IntegrityError` |
| Retry transient conflicts within limits | `ledger.run_with_retries` (deadlock/serialization/lock timeout, jittered backoff, `MAX_RETRIES`) |
| Outbox + Kafka, idempotent consumers, failed-event isolation | `app/publisher.py`, `app/worker.py`, `dead_letters` table |
| Persist accepted work before acknowledging | `POST /api/transfers?mode=async` → 202 PENDING, posted by the worker |
| Auth, roles, server-side authorization | JWT + bcrypt, `require_admin`, ownership checks (`app/security.py`) |
| Search by reference/account/status/date | `GET /api/transfers` |
| Audit trail (actor, time, outcome) | `audit_log`, `GET /api/admin/audit` |
| Reconciliation, balanced ledger | `ledger.reconcile`, `GET /api/admin/reconciliation` |
| Linked reversals, no deletion of posted history | `POST /api/transfers/{ref}/reverse` (admin) |
| Dashboard: throughput, latency, failures, reconciliation | Admin page + Prometheus/Grafana |
| Load tests, percentile latency, error rate | `loadtest/locustfile.py` |
| Reproducible container demo | `docker-compose.yml` |
| Shop checkout without overselling | `app/store.py`: conditional `UPDATE … WHERE stock >= qty` + `CHECK (stock >= 0)` |
| Refunds that keep history | `store.refund_order`: restock + linked ledger reversal, order marked REFUNDED |

## The shop

Log in, then use **Shop → Cart → Pay**. Every new user starts with simulated ₹10,000. The store's own ledger account
is `STORE-MERCHANT` (owned by the admin user); the admin can ship, deliver and refund orders (**Orders**) and add
products or restock (**Products**). 24 demo products are created on first start (`SEED_PRODUCTS=false` to disable).

* Payment, stock and the order row commit or roll back together; a failed payment leaves no trace except the audit log.
* The browser sends one `Idempotency-Key` per cart, so double-clicks and network retries never create two orders.
* The public catalogue is cached for a few seconds (`PRODUCT_CACHE_SECONDS`) to absorb browse traffic;
  checkout always re-checks stock and price under row locks.
* An order's payment can only be undone by refunding the order (the plain transfer-reversal endpoint refuses it).

## AI modules

| Module | Where to see it | Code |
|---|---|---|
| Fraud detection (Random Forest + Isolation Forest, reason codes, admin review queue, retraining from reviews) | **AI Lab → Fraud**, plus a what-if scorer | `app/ai/fraud.py` |
| Product recommendations (collaborative + content) | Shop, Cart, Insights | `app/ai/recommender.py` |
| Demand forecasting and restock advice (Gradient Boosting) | **AI Lab → Forecast** | `app/ai/forecast.py` |
| Spending insights (KMeans personas, trend, projection) | **Insights** | `app/ai/insights.py` |
| AI assistant (TF-IDF + Logistic Regression, answers from your own data) | **Assistant** | `app/ai/assistant.py`, `chat.py` |

First start trains all models (about 10 seconds) and saves them in `models/`; later starts load them instantly.
**To see the AI screens with data:** log in as `admin`, open **AI Lab → Overview → Generate demo data** (about 30 seconds). It creates
synthetic shoppers with five months of history and plays out fraud scenarios. Then log in as `demo01` / `Demo@12345` to see a user's insights.
Settings: `AI_ENABLED`, `AI_MODEL_DIR`, `AI_FRAUD_SCORING`, `AI_UTC_OFFSET_MINUTES` (default 330, India time).
Train and measure the ML models on their own (no database needed): `pytest --noconftest tests/test_ai_models.py`.

## Run the full stack (Docker)

```bash
cp .env.example .env        # then edit the secrets
docker compose up --build
```

* App + UI: http://localhost:8000 (API docs at `/docs`) — default admin `admin` / `Admin@12345` unless you set `ADMIN_PASSWORD`
* Prometheus: http://localhost:9090 · Grafana: http://localhost:3000 (dashboard *HV-FTMS Overview*)
* HTTPS demo (self-signed via Caddy): `docker compose --profile https up` → https://localhost
* Seed demo data: `docker compose exec api python -m scripts.seed --users 20`

## Run locally without Docker (SQLite, no Kafka)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
export DATABASE_URL=sqlite:///./dev.db AUTO_CREATE_TABLES=true BUS_BACKEND=none BCRYPT_ROUNDS=6
uvicorn app.main:app --reload
```

## Tests

```bash
pytest
```

Covers (see `tests/test_store.py` for the shop): atomic checkout, no overselling when 12 buyers race for 5 units,
rollback on payment failure, idempotent checkout, refunds, fulfilment flow, admin product management; plus auth/RBAC, balanced posting, validation, insufficient funds, ownership, idempotent retries (sequential and
concurrent), no-overdraw under parallel spends, deadlock-free opposite transfers, money conservation, outbox
publishing, consumer de-duplication, async posting, dead-lettering, reversals, audit, reconciliation tamper detection.
The tests run on SQLite for portability. SQLite serialises writers, so **row-lock behaviour must be confirmed on
PostgreSQL** via the load test below.

## Load test (the synopsis' 10-minute controlled test)

```bash
pip install -r requirements-dev.txt
locust -f loadtest/locustfile.py --host http://localhost:8000 --headless -u 100 -r 10 -t 10m --csv results/run1
```

The run ends with automatic checks: every replayed `Idempotency-Key` must return the original transfer, and
`/api/admin/reconciliation` must report `ok=true`. Record in your report: hardware, dataset size, concurrency,
outbox lag, posting latency and error rate. The **100 req/s with p95 < 2 s** figures in the synopsis are *targets*;
report whatever you actually measure.

Scaling notes: API capacity grows by running more `api` containers (one uvicorn process each, which keeps Prometheus
metrics exact); workers scale by adding `worker` containers (Kafka partitions = `KAFKA_PARTITIONS`). Watch the
PostgreSQL connection pool (`DB_POOL_SIZE`) and the hot funding account used only during registration.

## API summary

| Method & path | Purpose |
|---|---|
| `POST /api/auth/register`, `/login`, `GET /api/auth/me` | Accounts & tokens |
| `GET/POST /api/accounts`, `GET /api/accounts/{no}/ledger` | Balances, extra accounts, ledger lines |
| `POST /api/transfers` (+`Idempotency-Key`, `?mode=sync\|async`) | 201 done · 202 accepted · 200 replay · 422 failed |
| `GET /api/transfers`, `GET /api/transfers/{ref}` | Search / detail |
| `POST /api/transfers/{ref}/reverse` | Admin: linked reversal |
| `GET /api/admin/metrics`, `/reconciliation`, `/audit`, `/dead-letters` | Admin dashboard data |
| `GET /api/store/products`, `/categories` | Public catalogue (search, category filter) |
| `POST /api/store/orders` (+`Idempotency-Key`) | Checkout: 201 placed · 200 replay · 409 out of stock · 422 payment failed |
| `GET /api/store/orders`, `GET /api/store/orders/{ref}` | My orders (admin: all) |
| `POST /api/store/orders/{ref}/status`, `/refund` | Admin: ship/deliver, refund |
| `POST /api/store/products`, `PATCH /api/store/products/{id}`, `GET /api/store/admin/products` | Admin: manage catalogue and stock |
| `POST /api/ai/assistant`, `GET /api/ai/insights`, `GET /api/ai/recommendations`, `GET /api/ai/similar/{id}` | AI features for customers |
| `GET /api/ai/admin/overview`, `/fraud/alerts`, `/forecast`; `POST /fraud/alerts/{id}/review`, `/fraud/simulate`, `/retrain`, `/demo-data` | AI Lab (admin) |
| `GET /health`, `GET /metrics` | Ops |

## Security notes

* bcrypt password hashing; JWT role is re-read from the database on every request.
* Pydantic input validation; the UI renders data with `textContent` only (no HTML injection).
* Secrets come from environment variables; request bodies, passwords and tokens are never logged.
* Serve over HTTPS when deployed (Caddy profile provided). Change `SECRET_KEY`, `ADMIN_PASSWORD` and database passwords.
* Not production banking software: no rate limiting, MFA, KYC/AML or regulatory compliance.

## Backup-restore drill (synopsis §5.1 recovery)

```bash
docker compose exec postgres pg_dump -U ledger ledger > backup.sql
# restore into a scratch database, then verify:
curl -H "Authorization: Bearer <admin token>" http://localhost:8000/api/admin/reconciliation
```

## Migrations

`alembic upgrade head` runs automatically in the API container. Migration `0001` is the baseline; create later
changes with `alembic revision --autogenerate`.
