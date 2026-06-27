# AI-Powered Transaction Processing Pipeline

A backend API that ingests a dirty CSV of financial transactions, processes it
asynchronously through a Celery/Redis job queue, cleans and classifies the data,
flags anomalies, and uses an LLM (Gemini or any OpenRouter model, switchable via
`LLM_PROVIDER`) to produce a structured narrative summary — retrievable via a
polling API.

## Architecture

```
Client --> FastAPI (api) --> Postgres (jobs table, status=pending)
                         \--> Redis (Celery broker)

Celery worker <-- Redis
   |--> pandas cleaning (dates, currency, casing, dedupe)
   |--> anomaly detection (3x median, USD/domestic-merchant mismatch)
   |--> Gemini batch classification (uncategorised rows only)
   |--> Gemini narrative summary (one call, JSON output)
   |--> writes Transaction + JobSummary rows to Postgres, job.status=completed
```

- **API**: FastAPI (`app/main.py`)
- **DB**: PostgreSQL via SQLAlchemy (`app/models.py`, `app/database.py`)
- **Queue**: Celery + Redis (`app/celery_app.py`, `app/tasks.py`)
- **LLM**: pluggable via `LLM_PROVIDER` (`app/llm_client.py`):
  - `gemini` — Google Gemini (`google-generativeai`), or
  - `openrouter` — any OpenRouter model over its OpenAI-compatible
    `chat/completions` endpoint (default model: `openai/gpt-oss-20b:free`).

  Both paths share the same `tenacity`-based retry (3 attempts, exponential
  backoff) and a deterministic fallback (keyword-based categorisation /
  heuristic summary) if the LLM is unavailable or no API key is configured —
  the job still completes, marked `llm_failed`.

## Requirements

- Docker + Docker Compose
- (Optional) A free Gemini API key from https://aistudio.google.com/apikey, or
  an OpenRouter key from https://openrouter.ai/keys — without either, the
  pipeline still runs end-to-end using the fallback logic.

## Setup

```bash
cp .env.example .env
# Pick a provider and add its key to .env, e.g.:
#   LLM_PROVIDER=openrouter
#   OPENROUTER_API_KEY=your_key_here
#   OPENROUTER_MODEL=openai/gpt-oss-20b:free
# or:
#   LLM_PROVIDER=gemini
#   GEMINI_API_KEY=your_key_here

docker compose up --build
```

This starts Postgres, Redis, the FastAPI app (port 8000), and the Celery worker.
No manual migration step is needed — tables are created on API startup.

## API Usage

### 1. Upload a CSV

```bash
curl -X POST http://localhost:8000/jobs/upload \
  -F "file=@transactions.csv"
```

Response:
```json
{ "job_id": "3fa2...", "status": "pending" }
```

### 2. Poll job status

```bash
curl http://localhost:8000/jobs/3fa2.../status
```

```json
{
  "job_id": "3fa2...",
  "status": "completed",
  "filename": "transactions.csv",
  "row_count_raw": 96,
  "row_count_clean": 88,
  "created_at": "...",
  "completed_at": "...",
  "summary": {
    "total_spend_inr": 1234567.0,
    "total_spend_usd": 1234.0,
    "top_merchants": ["Flipkart", "Amazon", "Ola"],
    "anomaly_count": 9,
    "risk_level": "medium"
  }
}
```

### 3. Fetch full results

```bash
curl http://localhost:8000/jobs/3fa2.../results
```

Returns cleaned transactions, the anomaly subset, per-category spend
breakdown, and the LLM narrative summary.

### 4. List jobs

```bash
curl http://localhost:8000/jobs
curl "http://localhost:8000/jobs?status=completed"
```

## Processing Pipeline Details

1. **Cleaning** (`app/cleaning.py`): dates normalised to ISO 8601 (handles both
   `DD-MM-YYYY` and `YYYY/MM/DD`), `$` stripped from amounts, status/currency
   uppercased, blank categories set to `Uncategorised`, exact duplicate rows
   removed.
2. **Anomaly detection** (`app/tasks.py::detect_anomalies`): per-account median
   amount computed; transactions over 3x that median are flagged, as are USD
   transactions against domestic-only merchants (Swiggy, Ola, IRCTC).
3. **LLM classification**: rows still `Uncategorised` after cleaning are sent
   to Gemini in a single batched call (not one call per row) to assign a
   category.
4. **LLM narrative summary**: one Gemini call returns total spend by currency,
   top 3 merchants, anomaly count, a short narrative, and a risk level.
5. **Retry logic**: each LLM call retries up to 3 times with exponential
   backoff; on exhaustion the batch is marked `llm_failed=true` and the
   pipeline continues with the fallback heuristic rather than failing the job.

## Notes on Scale / Trade-offs

This is an internship-scope implementation. Known limits at higher volume:
synchronous Postgres writes per row in the worker, a single Celery
concurrency setting, and one LLM call per uncategorised batch per job (no
cross-job batching or caching). See the accompanying architecture diagram and
video walkthrough for the discussion of where this breaks at 100x scale and
how it would be re-architected for production.
