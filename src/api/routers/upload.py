"""
POST /upload -- single AND bulk uploads through this one endpoint
(List[UploadFile]), with no separate single/bulk mode. For each file: save it
to disk, create a Job row (status=queued), enqueue a Celery task and return
the job_id immediately. Processing happens in the background, so the upload
request never blocks. One file = one job with its own independent status
(the frontend updates each row on its own, without waiting on others).
"""
import os
import uuid

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy.orm import Session

from src.api.config import settings
from src.api.database import get_db
from src.api.models import Job, JobStatus
from src.api.schemas import JobOut, UploadResponse
from src.api.tasks import process_invoice

router = APIRouter()


def _validate_file(file: UploadFile):
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in settings.allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail=f"{file.filename}: unsupported file type '{ext}' (allowed: {settings.allowed_extensions})",
        )


@router.post("/upload", response_model=UploadResponse)
async def upload_invoices(files: list[UploadFile] = File(...), db: Session = Depends(get_db)):
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded")

    os.makedirs(settings.upload_dir, exist_ok=True)
    jobs = []

    for file in files:
        _validate_file(file)
        contents = await file.read()
        if len(contents) > settings.max_upload_mb * 1024 * 1024:
            raise HTTPException(
                status_code=400,
                detail=f"{file.filename}: exceeds {settings.max_upload_mb}MB limit",
            )

        ext = os.path.splitext(file.filename)[1].lower()
        stored_name = f"{uuid.uuid4()}{ext}"
        stored_path = os.path.join(settings.upload_dir, stored_name)
        with open(stored_path, "wb") as f:
            f.write(contents)

        job = Job(filename=file.filename, file_path=stored_path, status=JobStatus.QUEUED.value)
        db.add(job)
        db.commit()
        db.refresh(job)

        process_invoice.delay(job.id)  # enqueued in the background - does not block here
        db.refresh(job)  # in case the task already changed the status (Celery eager mode or a
        # very fast worker), so the response shows the latest state. In a real async deployment
        # this is harmless (nothing has changed yet, so it correctly shows "queued").
        jobs.append(job)

    return UploadResponse(jobs=[JobOut.model_validate(j) for j in jobs])
