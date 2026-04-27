"""
HTTP wrapper around the ingestion pipelines, deployed on Cloud Run.

Endpoints:
  GET  /                           Health check.
  POST /extract/form               Multipart upload (image) → form pipeline.
  POST /extract/voice              Multipart upload (audio) → voice pipeline.
  POST /extract/situational        Multipart upload (image) → situational pipeline.

Each extract endpoint accepts a single file under field name "file", runs the
matching pipeline, optionally writes the result to Firestore (if ?live=1),
and returns the Need JSON.

Cloud Run runs as a service account by default. For Firestore access, the
default Cloud Run SA needs the Firestore User role on this project — granted
once via gcloud iam policy-binding. GOOGLE_APPLICATION_CREDENTIALS is NOT
needed at runtime; the firebase-admin SDK auto-detects the SA in Cloud Run.

For Gemini, we still need GOOGLE_API_KEY. We pass it via Cloud Run's secret
mount (Secret Manager → env var), wired during deploy.
"""

from __future__ import annotations

import os
import sys
import tempfile
import traceback
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import JSONResponse

# Pipeline imports — these must be on PYTHONPATH at deploy time.
# Cloud Run from-source picks up the repo layout, so `pipeline.*` works.
from pipeline.extract_form import extract_form
from pipeline.extract_voice import extract_voice
from pipeline.extract_situational import extract_situational

app = FastAPI(title="Needs Intelligence Layer")


# ---------- Health ----------

@app.get("/")
def health() -> dict:
    """Basic health check. Cloud Run pings this on boot."""
    return {
        "service": "needs-intelligence-layer",
        "status": "ok",
        "endpoints": [
            "POST /extract/form",
            "POST /extract/voice",
            "POST /extract/situational",
        ],
    }


# ---------- Helpers ----------

def _save_upload(upload: UploadFile, suffix: str) -> Path:
    """Persist an uploaded file to a temp path the pipeline can read.

    The pipelines expect filesystem paths (Path objects), not byte streams.
    Using NamedTemporaryFile with delete=False so we control deletion after
    the pipeline reads it.
    """
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    try:
        contents = upload.file.read()
        tmp.write(contents)
        tmp.flush()
    finally:
        tmp.close()
    return Path(tmp.name)


def _run_pipeline(pipeline_fn, upload: UploadFile, suffix: str) -> dict:
    """Common path: save upload → run pipeline → return Need as dict.

    Errors propagate as HTTP 500 with traceback in body (helpful while
    debugging Cloud Run issues; tighten before any public traffic).
    """
    if upload is None or upload.filename is None:
        raise HTTPException(status_code=400, detail="No file uploaded.")

    tmp_path = _save_upload(upload, suffix)
    try:
        need = pipeline_fn(tmp_path)
        return need.model_dump(mode="json")
    except Exception as e:
        # Print to stderr so it lands in Cloud Run logs.
        traceback.print_exc(file=sys.stderr)
        raise HTTPException(
            status_code=500,
            detail=f"{type(e).__name__}: {e}",
        )
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass


# ---------- Endpoints ----------

@app.post("/extract/form")
def extract_form_endpoint(file: UploadFile = File(...)) -> JSONResponse:
    """Form image → Need JSON.

    Accepts JPG/PNG/WebP. The pipeline picks the MIME from the extension,
    so the suffix matters. If the upload has no extension we fall back to
    .jpg (Gemini handles it, the pipeline's MIME map will succeed).
    """
    suffix = Path(file.filename or "").suffix or ".jpg"
    return JSONResponse(_run_pipeline(extract_form, file, suffix))


@app.post("/extract/voice")
def extract_voice_endpoint(file: UploadFile = File(...)) -> JSONResponse:
    """Voice note → Need JSON. Accepts m4a, mp3, wav, etc."""
    suffix = Path(file.filename or "").suffix or ".m4a"
    return JSONResponse(_run_pipeline(extract_voice, file, suffix))


@app.post("/extract/situational")
def extract_situational_endpoint(file: UploadFile = File(...)) -> JSONResponse:
    """Situational photo → Need JSON. Accepts JPG/PNG/WebP."""
    suffix = Path(file.filename or "").suffix or ".jpg"
    return JSONResponse(_run_pipeline(extract_situational, file, suffix))
