import os
import uuid
from typing import Optional

from fastapi import FastAPI, UploadFile, File, HTTPException, Depends, Query
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base, engine, get_db
from app.models import Job, JobStatus, Transaction, JobSummary
from app.schemas import (
    JobUploadResponse,
    JobStatusResponse,
    JobResultsResponse,
    TransactionOut,
    JobListItem,
)
from app.tasks import process_transactions_job

app = FastAPI(title="AI-Powered Transaction Processing Pipeline")

Base.metadata.create_all(bind=engine)


@app.post("/jobs/upload", response_model=JobUploadResponse)
def upload_job(file: UploadFile = File(...), db: Session = Depends(get_db)):
    if not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only CSV files are accepted")

    job_id = str(uuid.uuid4())
    file_path = os.path.join(settings.upload_dir, f"{job_id}.csv")

    contents = file.file.read()
    if not contents:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    with open(file_path, "wb") as f:
        f.write(contents)

    job = Job(id=job_id, filename=file.filename, status=JobStatus.pending)
    db.add(job)
    db.commit()

    process_transactions_job.delay(job_id, file_path)

    return JobUploadResponse(job_id=job_id, status=job.status.value)


@app.get("/jobs/{job_id}/status", response_model=JobStatusResponse)
def get_job_status(job_id: str, db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    summary_dict = None
    if job.status == JobStatus.completed and job.summary is not None:
        summary_dict = {
            "total_spend_inr": job.summary.total_spend_inr,
            "total_spend_usd": job.summary.total_spend_usd,
            "top_merchants": job.summary.top_merchants,
            "anomaly_count": job.summary.anomaly_count,
            "risk_level": job.summary.risk_level,
        }

    return JobStatusResponse(
        job_id=job.id,
        status=job.status.value,
        filename=job.filename,
        row_count_raw=job.row_count_raw or 0,
        row_count_clean=job.row_count_clean or 0,
        created_at=job.created_at,
        completed_at=job.completed_at,
        error_message=job.error_message,
        summary=summary_dict,
    )


@app.get("/jobs/{job_id}/results", response_model=JobResultsResponse)
def get_job_results(job_id: str, db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status != JobStatus.completed:
        raise HTTPException(
            status_code=409, detail=f"Job is not completed yet (status={job.status.value})"
        )

    transactions = db.query(Transaction).filter(Transaction.job_id == job_id).all()
    anomalies = [t for t in transactions if t.is_anomaly]

    category_breakdown = {}
    for t in transactions:
        category_breakdown[t.category] = category_breakdown.get(t.category, 0.0) + (
            t.amount or 0.0
        )

    summary_dict = None
    if job.summary is not None:
        summary_dict = {
            "total_spend_inr": job.summary.total_spend_inr,
            "total_spend_usd": job.summary.total_spend_usd,
            "top_merchants": job.summary.top_merchants,
            "anomaly_count": job.summary.anomaly_count,
            "narrative": job.summary.narrative,
            "risk_level": job.summary.risk_level,
            "llm_failed": job.summary.llm_failed,
        }

    return JobResultsResponse(
        job_id=job.id,
        status=job.status.value,
        transactions=[TransactionOut.model_validate(t) for t in transactions],
        anomalies=[TransactionOut.model_validate(t) for t in anomalies],
        category_breakdown=category_breakdown,
        summary=summary_dict,
    )


@app.get("/jobs", response_model=list[JobListItem])
def list_jobs(
    status: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    query = db.query(Job)
    if status:
        try:
            status_enum = JobStatus(status)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid status: {status}")
        query = query.filter(Job.status == status_enum)

    jobs = query.order_by(Job.created_at.desc()).all()
    return [
        JobListItem(
            job_id=j.id,
            filename=j.filename,
            status=j.status.value,
            row_count=j.row_count_raw or 0,
            created_at=j.created_at,
        )
        for j in jobs
    ]


@app.get("/health")
def health():
    return {"status": "ok"}
