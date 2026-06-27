# AI-Powered Transaction Processing Pipeline

A backend service that ingests a messy CSV of financial transactions, processes it **asynchronously** through a Celery + Redis job queue, **cleans and normalizes** the data, **flags anomalies**, and uses an **LLM** to classify uncategorized transactions and generate a structured spending narrative — all retrievable through a simple polling API.

Built for the Alemeno Backend + DevOps Internship assignment.

> **One command to run everything:** `docker compose up --build` — API, worker, Redis, and Postgres all start together. No manual setup steps.

---

## Table of Contents

- [Architecture](#architecture)
- [Tech Stack](#tech-stack)
- [Project Structure](#project-structure)
- [Prerequisites](#prerequisites)
- [Quick Start](#quick-start)
- [Environment Variables](#environment-variables)
- [API Reference](#api-reference)
- [Data Model](#data-model)
- [Processing Pipeline](#processing-pipeline)
- [LLM Provider & Failure Handling](#llm-provider--failure-handling)
- [Verifying It Works](#verifying-it-works)
- [Scaling Notes](#scaling-notes)
- [Submission Artifacts](#submission-artifacts)

---

## Architecture

```
Client
  │  1. POST /jobs/upload (multipart CSV)
  ▼
FastAPI (api)
  │  2. save CSV to shared volume
  │  3. insert Job row in Postgres (status=pending)
  │  4. enqueue task on Redis, return job_id immediately
  ▼
Redis (Celery broker + result backend)
  │  5. dequeue
  ▼
Celery Worker
  │  6. clean data + run anomaly rules
  │  7. call LLM Provider (Gemini / OpenRouter) — batched classify + 1 narrative call
  │  8. write Transaction + JobSummary rows to Postgres, set Job.status=completed
  ▲
  │  9. GET /jobs/{id}/status, GET /jobs/{id}/results  ◄── client polls, api reads from Postgres
Client
```

A full diagram (with the docker-compose network boundary, request lifecycle, and the cleaning/anomaly rules) is included in [`architecture.drawio`](architecture.drawio) — open it at [app.diagrams.net](https://app.diagrams.net) (File → Open from device).

## Tech Stack

| Concern           | Choice                                  | Why                                                                 |
|--------------------|------------------------------------------|----------------------------------------------------------------------|
| API framework      | FastAPI                                 | Native async I/O, automatic OpenAPI docs, Pydantic validation        |
| Database           | PostgreSQL 16 + SQLAlchemy 2.0          | Relational data (Job → Transaction/JobSummary via FK)                |
| Job queue          | Celery 5 + Redis 7                      | Decouples slow CSV/LLM work from the request thread                  |
| Data cleaning      | pandas                                  | Vectorized date/currency/dedupe operations over ~100 rows            |
| LLM                | Google Gemini *or* any OpenRouter model | Pluggable via `LLM_PROVIDER`; both free-tier friendly                |
| Retry              | tenacity                                | Exponential backoff, 3 attempts, before falling back to heuristics   |
| Containerization   | Docker + Docker Compose                 | Single-command, reproducible startup for grading                     |

## Project Structure

```
.
├── app/
│   ├── main.py          # FastAPI app & routes
│   ├── models.py         # SQLAlchemy models: Job, Transaction, JobSummary
│   ├── schemas.py        # Pydantic request/response schemas
│   ├── database.py       # Engine/session setup
│   ├── config.py         # Settings (env-driven)
│   ├── celery_app.py     # Celery app + broker config
│   ├── tasks.py           # process_transactions_job — the full pipeline
│   ├── cleaning.py       # Data cleaning (dates, currency, casing, dedupe)
│   └── llm_client.py     # Gemini / OpenRouter client, retry + fallback logic
├── transactions.csv      # Sample input file
├── architecture.drawio   # System diagram
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .env.example
└── README.md
```

## Prerequisites

- Docker and Docker Compose (Docker Desktop on Windows/Mac, or the Compose plugin on Linux)
- *(Optional)* A free LLM API key:
  - Gemini: [aistudio.google.com/apikey](https://aistudio.google.com/apikey)
  - OpenRouter: [openrouter.ai/keys](https://openrouter.ai/keys)

  Without a key, the pipeline still completes every job end-to-end using a deterministic fallback (see [LLM Provider & Failure Handling](#llm-provider--failure-handling)).

## Quick Start

```bash
git clone <this-repo-url>
cd Almeno-Assignment

cp .env.example .env
# Open .env and set your LLM provider + key, e.g.:
#   LLM_PROVIDER=gemini
#   GEMINI_API_KEY=your_key_here
# or:
#   LLM_PROVIDER=openrouter
#   OPENROUTER_API_KEY=your_key_here
#   OPENROUTER_MODEL=openai/gpt-oss-20b:free

docker compose up --build
```

This brings up four containers: `db` (Postgres), `redis`, `api` (FastAPI on port `8000`), and `worker` (Celery). Tables are created automatically on API startup — no migration step needed.

Once it's up:

```bash
curl http://localhost:8000/health
# {"status":"ok"}
```

## Environment Variables

All variables live in `.env` (copy from `.env.example`). Defaults shown are what the containers use out of the box.

| Variable                | Default                                              | Description                                                        |
|--------------------------|-------------------------------------------------------|----------------------------------------------------------------------|
| `POSTGRES_USER`           | `txnuser`                                             | Postgres username                                                   |
| `POSTGRES_PASSWORD`       | `txnpass`                                             | Postgres password                                                   |
| `POSTGRES_DB`             | `txndb`                                               | Postgres database name                                              |
| `DATABASE_URL`            | `postgresql://txnuser:txnpass@db:5432/txndb`          | Full SQLAlchemy connection string used by `api`/`worker`            |
| `CELERY_BROKER_URL`       | `redis://redis:6379/0`                                | Redis URL used as the Celery broker                                 |
| `CELERY_RESULT_BACKEND`   | `redis://redis:6379/0`                                | Redis URL used as the Celery result backend                         |
| `LLM_PROVIDER`            | `gemini`                                              | `gemini` or `openrouter`                                             |
| `GEMINI_API_KEY`          | *(empty)*                                             | Required if `LLM_PROVIDER=gemini`                                    |
| `LLM_MODEL`               | `gemini-flash-latest`                                 | Gemini model name                                                    |
| `OPENROUTER_API_KEY`      | *(empty)*                                             | Required if `LLM_PROVIDER=openrouter`                                |
| `OPENROUTER_MODEL`        | `openai/gpt-oss-20b:free`                             | Any model slug from [openrouter.ai/models](https://openrouter.ai/models) |

Host-side port mappings (`docker-compose.yml`) are `5433→5432` for Postgres and `6380→6379` for Redis, to avoid colliding with any local Postgres/Redis you may already have running. The API is exposed on `8000` as usual. Internal container-to-container traffic is unaffected — services still address each other as `db:5432` and `redis:6379`.

## API Reference

### `POST /jobs/upload`

Uploads a CSV, validates it, creates a `Job` row (`status=pending`), enqueues the Celery task, and returns immediately.

```bash
curl -X POST http://localhost:8000/jobs/upload \
  -F "file=@transactions.csv"
```

```json
{ "job_id": "552d4cd6-4602-4470-b675-011d060a0fef", "status": "pending" }
```

Returns `400` if the file isn't a `.csv` or is empty.

### `GET /jobs/{job_id}/status`

Returns the current job status. Once `completed`, includes a high-level `summary`.

```bash
curl http://localhost:8000/jobs/552d4cd6-4602-4470-b675-011d060a0fef/status
```

```json
{
  "job_id": "552d4cd6-4602-4470-b675-011d060a0fef",
  "status": "completed",
  "filename": "transactions.csv",
  "row_count_raw": 95,
  "row_count_clean": 85,
  "created_at": "2026-06-26T14:53:18.006359Z",
  "completed_at": "2026-06-26T14:53:30.324770Z",
  "error_message": null,
  "summary": {
    "total_spend_inr": 1032918.22,
    "total_spend_usd": 35219.2,
    "top_merchants": ["Ola", "Flipkart", "Jio Recharge"],
    "anomaly_count": 5,
    "risk_level": "medium"
  }
}
```

`status` is one of `pending`, `processing`, `completed`, `failed`.

### `GET /jobs/{job_id}/results`

Returns the full structured output: every cleaned transaction, the anomaly subset, a per-category spend breakdown, and the LLM narrative summary. Returns `409` if the job hasn't completed yet, `404` if the job doesn't exist.

```bash
curl http://localhost:8000/jobs/552d4cd6-4602-4470-b675-011d060a0fef/results
```

```json
{
  "job_id": "552d4cd6-4602-4470-b675-011d060a0fef",
  "status": "completed",
  "transactions": [
    {
      "txn_id": "TXN1065",
      "date": "2024-09-04",
      "merchant": "Flipkart",
      "amount": 10882.55,
      "currency": "INR",
      "status": "SUCCESS",
      "category": "Shopping",
      "account_id": "ACC003",
      "notes": "Refund expected",
      "is_anomaly": false,
      "anomaly_reason": null,
      "llm_category": null,
      "llm_failed": false
    }
  ],
  "anomalies": [ /* same shape, only is_anomaly=true rows */ ],
  "category_breakdown": { "Shopping": 45211.30, "Food": 38120.50, "...": 0 },
  "summary": {
    "total_spend_inr": 1032918.22,
    "total_spend_usd": 35219.2,
    "top_merchants": ["Ola", "Flipkart", "Jio Recharge"],
    "anomaly_count": 5,
    "narrative": "The transaction volume is highly dominated by INR-denominated spending, with significant portions allocated to Travel and Shopping...",
    "risk_level": "medium",
    "llm_failed": false
  }
}
```

### `GET /jobs`

Lists all jobs, newest first. Supports filtering by status.

```bash
curl http://localhost:8000/jobs
curl "http://localhost:8000/jobs?status=completed"
```

```json
[
  {
    "job_id": "552d4cd6-4602-4470-b675-011d060a0fef",
    "filename": "transactions.csv",
    "status": "completed",
    "row_count": 95,
    "created_at": "2026-06-26T14:53:18.006359Z"
  }
]
```

### `GET /health`

Simple liveness check, returns `{"status": "ok"}`.

Interactive OpenAPI docs are also available at `http://localhost:8000/docs`.

## Data Model

```
Job
├─ id (UUID, PK)
├─ filename
├─ status            pending | processing | completed | failed
├─ row_count_raw
├─ row_count_clean
├─ created_at / completed_at
└─ error_message

Transaction (FK -> Job)
├─ txn_id, date, merchant, amount, currency, status, category, account_id, notes
├─ is_anomaly, anomaly_reason
└─ llm_category, llm_raw_response, llm_failed

JobSummary (FK -> Job, 1:1)
├─ total_spend_inr, total_spend_usd
├─ top_merchants (JSON), anomaly_count
├─ narrative, risk_level
└─ llm_failed
```

See [`app/models.py`](app/models.py) for the full SQLAlchemy definitions.

## Processing Pipeline

When the worker dequeues a job ([`app/tasks.py`](app/tasks.py)), it runs these steps in order:

1. **Cleaning** ([`app/cleaning.py`](app/cleaning.py))
   - Dates normalized to ISO 8601 — handles both `DD-MM-YYYY` and `YYYY/MM/DD` input formats
   - `$` prefix stripped from `amount`, parsed as float
   - `status` and `currency` uppercased (fixes `inr`/`failed` casing inconsistencies)
   - Blank `category` filled with `Uncategorised`
   - Exact duplicate rows dropped

2. **Anomaly detection** (`detect_anomalies`)
   - Flags a transaction if `amount` exceeds **3× the median amount for that `account_id`**
   - Flags a transaction if `currency=USD` on a **domestic-only merchant** (Swiggy, Ola, IRCTC)

3. **LLM classification** — every row still `Uncategorised` after cleaning is sent to the LLM in **one batched call** (never one call per row) to assign a category from: `Food`, `Shopping`, `Travel`, `Transport`, `Utilities`, `Cash Withdrawal`, `Entertainment`, `Other`.

4. **LLM narrative summary** — a single LLM call returns total spend by currency, top 3 merchants, anomaly count, a 2-3 sentence narrative, and a `risk_level` (`low`/`medium`/`high`).

5. **Retry & fallback** — each LLM call retries up to 3 times with exponential backoff (`tenacity`). If all retries fail, that batch is marked `llm_failed=true` and a deterministic fallback (keyword-based categorization / heuristic summary) is used instead — **the job always completes**, it never fails the whole pipeline because of an LLM outage.

6. Results are written as `Transaction` + `JobSummary` rows, and `Job.status` is set to `completed`.

## LLM Provider & Failure Handling

The LLM integration ([`app/llm_client.py`](app/llm_client.py)) is provider-agnostic via `LLM_PROVIDER`:

- **`gemini`** — uses `google-generativeai` against the model in `LLM_MODEL`.
- **`openrouter`** — calls OpenRouter's OpenAI-compatible `chat/completions` endpoint with `requests`, using the model in `OPENROUTER_MODEL`. Useful as a backup when a provider's free tier is rate-limited.

Both paths share the same retry policy and fallback. If no key is configured for the active provider, every LLM call fails immediately and falls back — the pipeline still produces a complete, correctly-shaped result with `llm_failed: true` so the degradation is visible in the API response, not silently hidden.

## Verifying It Works

```bash
# 1. Everything healthy?
docker compose ps

# 2. Upload the sample file
JOB_ID=$(curl -s -X POST http://localhost:8000/jobs/upload -F "file=@transactions.csv" | python -c "import json,sys;print(json.load(sys.stdin)['job_id'])")

# 3. Poll until completed
curl http://localhost:8000/jobs/$JOB_ID/status

# 4. Inspect full results
curl http://localhost:8000/jobs/$JOB_ID/results
```

A clean run against the bundled `transactions.csv` (95 rows) consistently produces 85 cleaned rows and 5 flagged anomalies.

## Scaling Notes

This is an internship-scope implementation; at 100× traffic the first things to break are: per-row ORM inserts in the worker (no bulk write), a single Celery worker at `concurrency=2`, the local `uploads/` volume (doesn't work across multiple worker hosts), and third-party LLM rate limits (`gemini-2.0-flash` hit a hard zero-quota response on this project's key during development — switching models was the actual fix, not retries).

For production scale: bulk inserts (`COPY`/`bulk_insert_mappings`) instead of row-by-row `db.add()`, object storage (S3) instead of a local volume so any autoscaled worker can pick up any job, a read replica + connection pooling (PgBouncer) to separate the polling-heavy `/status`/`/results` reads from the worker's writes, and LLM response caching plus a circuit breaker instead of relying on retries alone. Full discussion in the submission video.

## Submission Artifacts

- **Architecture diagram:** [`architecture.drawio`](architecture.drawio) — open at [app.diagrams.net](https://app.diagrams.net)
- **3-minute technical walkthrough video:** _add public link here_
