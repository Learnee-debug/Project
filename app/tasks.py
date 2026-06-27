import logging
from collections import Counter
from datetime import datetime, timezone

import pandas as pd

from app.celery_app import celery_app
from app.cleaning import clean_dataframe
from app.database import SessionLocal
from app.llm_client import classify_transactions_batch, generate_narrative_summary
from app.models import Job, JobStatus, Transaction, JobSummary

logger = logging.getLogger(__name__)

DOMESTIC_ONLY_BRANDS = {"swiggy", "ola", "irctc"}


def detect_anomalies(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["is_anomaly"] = False
    df["anomaly_reason"] = None

    medians = df.groupby("account_id")["amount"].median()
    for idx, row in df.iterrows():
        reasons = []
        median = medians.get(row["account_id"])
        if median is not None and median > 0 and row["amount"] is not None:
            if row["amount"] > 3 * median:
                reasons.append("amount exceeds 3x account median")
        merchant_lower = (row["merchant"] or "").strip().lower()
        if row["currency"] == "USD" and merchant_lower in DOMESTIC_ONLY_BRANDS:
            reasons.append("USD currency on domestic-only merchant")
        if reasons:
            df.at[idx, "is_anomaly"] = True
            df.at[idx, "anomaly_reason"] = "; ".join(reasons)
    return df


def classify_missing_categories(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["llm_category"] = None
    df["llm_failed"] = False

    needs_classification = df[df["category"] == "Uncategorised"]
    if needs_classification.empty:
        return df

    rows = [
        {
            "txn_id": idx,  # dataframe row index, used only to map LLM response back
            "merchant": row["merchant"],
            "notes": row["notes"],
        }
        for idx, row in needs_classification.iterrows()
    ]
    result = classify_transactions_batch(rows)
    categories = result["categories"]
    llm_failed = result["llm_failed"]

    for idx in needs_classification.index:
        cat = categories.get(str(idx))
        df.at[idx, "llm_category"] = cat
        df.at[idx, "llm_failed"] = llm_failed
        if cat:
            df.at[idx, "category"] = cat

    return df


def build_stats(df: pd.DataFrame) -> dict:
    success_df = df[df["status"] == "SUCCESS"]
    total_by_currency = success_df.groupby("currency")["amount"].sum().to_dict()
    merchant_counts = Counter(df["merchant"])
    top_merchants = [m for m, _ in merchant_counts.most_common(3)]
    anomaly_count = int(df["is_anomaly"].sum())
    category_breakdown = df.groupby("category")["amount"].sum().to_dict()

    return {
        "total_spend_by_currency": {k: float(v) for k, v in total_by_currency.items()},
        "top_merchants": top_merchants,
        "anomaly_count": anomaly_count,
        "category_breakdown": {k: float(v) for k, v in category_breakdown.items()},
    }


@celery_app.task(bind=True, name="process_transactions_job")
def process_transactions_job(self, job_id: str, file_path: str):
    db = SessionLocal()
    try:
        job = db.query(Job).filter(Job.id == job_id).first()
        if job is None:
            return

        job.status = JobStatus.processing
        db.commit()

        raw_df = pd.read_csv(file_path, dtype=str)
        row_count_raw = len(raw_df)

        df = clean_dataframe(raw_df)
        row_count_clean = len(df)

        df = detect_anomalies(df)
        df = classify_missing_categories(df)

        stats = build_stats(df)
        narrative = generate_narrative_summary(stats)

        db.query(Transaction).filter(Transaction.job_id == job_id).delete()

        for _, row in df.iterrows():
            txn = Transaction(
                job_id=job_id,
                txn_id=row.get("txn_id"),
                date=row.get("date"),
                merchant=row.get("merchant"),
                amount=row.get("amount"),
                currency=row.get("currency"),
                status=row.get("status"),
                category=row.get("category"),
                account_id=row.get("account_id"),
                notes=row.get("notes"),
                is_anomaly=bool(row.get("is_anomaly")),
                anomaly_reason=row.get("anomaly_reason"),
                llm_category=row.get("llm_category"),
                llm_failed=bool(row.get("llm_failed")),
            )
            db.add(txn)

        total_inr = stats["total_spend_by_currency"].get("INR", 0.0)
        total_usd = stats["total_spend_by_currency"].get("USD", 0.0)

        summary = db.query(JobSummary).filter(JobSummary.job_id == job_id).first()
        if summary is None:
            summary = JobSummary(job_id=job_id)
            db.add(summary)

        summary.total_spend_inr = total_inr
        summary.total_spend_usd = total_usd
        summary.top_merchants = narrative.get("top_merchants", stats["top_merchants"])
        summary.anomaly_count = stats["anomaly_count"]
        summary.narrative = narrative.get("narrative")
        summary.risk_level = narrative.get("risk_level")
        summary.llm_failed = narrative.get("llm_failed", False)

        job.row_count_raw = row_count_raw
        job.row_count_clean = row_count_clean
        job.status = JobStatus.completed
        job.completed_at = datetime.now(timezone.utc)
        db.commit()

    except Exception as exc:
        logger.exception("Job %s failed", job_id)
        db.rollback()
        job = db.query(Job).filter(Job.id == job_id).first()
        if job is not None:
            job.status = JobStatus.failed
            job.error_message = str(exc)
            db.commit()
    finally:
        db.close()
