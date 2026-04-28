"""
HTTP wrapper around the ingestion pipelines + frontend-facing registration
endpoints. Deployed on Cloud Run.

Endpoints:
  GET  /                           Health check.
  POST /extract/form               Multipart upload (image) -> form pipeline.
  POST /extract/voice              Multipart upload (audio) -> voice pipeline.
  POST /extract/situational        Multipart upload (image) -> situational pipeline.
  POST /volunteer/register         JSON -> write volunteer to Firestore /volunteers.
  POST /ngo/register               JSON -> write NGO to Firestore /ngos.

Volunteer + NGO registration:
  Frontend POSTs JSON. Server validates, geocodes the city to lat/lng using
  the pipeline's existing region-locked Nominatim wrapper, and writes the
  document directly to Firestore via firebase-admin. firebase-admin is the
  same SDK the pipeline uses for /needs, so credentials, project, and region
  are already configured at module load time.

  Volunteers are matchable immediately (no verification gate). NGOs land
  with verificationStatus='pending' and require coordinator approval before
  their needs feed the matcher -- mirrors the Need verification flow.
"""

from __future__ import annotations

import os
import sys
import tempfile
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
from ulid import ULID

# Pipeline imports.
from pipeline.extract_form import extract_form
from pipeline.extract_voice import extract_voice
from pipeline.extract_situational import extract_situational
from pipeline.geo import geocode_address
from schema.need import SKILL_VOCAB

# Firebase Admin -- reuses the credential resolution the pipeline already
# uses (GOOGLE_APPLICATION_CREDENTIALS in dev, default Cloud Run SA in prod).
import firebase_admin
from firebase_admin import firestore

if not firebase_admin._apps:
    try:
        firebase_admin.initialize_app()
    except ValueError:
        pass  # already initialized

_db = firestore.client()


# ---------- App + CORS ----------

app = FastAPI(title="Needs Intelligence Layer")

# CORS: allow_credentials=False because we use '*' for origins. The CORS
# spec disallows credentials with wildcard origins; setting allow_credentials
# to True silently breaks browser CORS handling. We don't use cookies.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------- Data Models ----------

class VolunteerRegistration(BaseModel):
    """Schema the frontend POSTs for volunteer signup.

    `skills` must be values from SKILL_VOCAB; out-of-vocab values are
    rejected so the matcher's exact-string overlap actually fires.
    """
    fullName: str = Field(..., min_length=1)
    email: str
    phone: str
    age: int = Field(..., ge=13, le=100)
    state: str
    city: str = Field(..., description="City for geocoding; lat/lng resolved server-side.")
    skills: list[str] = Field(default_factory=list)

    @field_validator("skills")
    @classmethod
    def validate_skills(cls, v: list[str]) -> list[str]:
        bad = [s for s in v if s not in SKILL_VOCAB]
        if bad:
            raise ValueError(
                f"Unknown skills: {bad}. Must be from canonical list: {SKILL_VOCAB}"
            )
        return v


class NGORegistration(BaseModel):
    """Schema the frontend POSTs for NGO signup.

    `registrationId` is the legal-registration code (12A/80G, Darpan, or
    Society). `referencePhones` are 2 phone numbers for the coordinator
    to call during the manual verification step.
    """
    name: str = Field(..., min_length=1)
    registrationType: str = Field(
        ..., description="One of: 12A/80G, Darpan, Society, Other"
    )
    registrationId: str = Field(..., min_length=1)
    operatingRegion: str = Field(
        ..., description="City + state, e.g. 'Ludhiana, Punjab'"
    )
    contactName: str
    contactEmail: str
    contactPhone: str
    referencePhones: list[str] = Field(
        default_factory=list,
        description="Up to 2 reference phone numbers for verification.",
    )


# ---------- Health ----------

@app.get("/")
def health() -> dict:
    return {
        "service": "needs-intelligence-layer",
        "status": "ok",
        "endpoints": [
            "POST /extract/form",
            "POST /extract/voice",
            "POST /extract/situational",
            "POST /volunteer/register",
            "POST /ngo/register",
        ],
    }


# ---------- Helpers ----------

def _save_upload(upload: UploadFile, suffix: str) -> Path:
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    try:
        contents = upload.file.read()
        tmp.write(contents)
        tmp.flush()
    finally:
        tmp.close()
    return Path(tmp.name)


def _run_pipeline(pipeline_fn, upload: UploadFile, suffix: str) -> dict:
    if upload is None or upload.filename is None:
        raise HTTPException(status_code=400, detail="No file uploaded.")
    tmp_path = _save_upload(upload, suffix)
    try:
        need = pipeline_fn(tmp_path)
        return need.model_dump(mode="json")
    except Exception as e:
        traceback.print_exc(file=sys.stderr)
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass


def _geocode_or_none(text: str) -> tuple[Optional[float], Optional[float]]:
    """Forward-geocode text via region-locked Nominatim. Returns (lat, lng) or
    (None, None) if Nominatim can't resolve it. Failure is non-fatal; the
    matcher will skip distance scoring for documents without coords.
    """
    try:
        result = geocode_address(text)
        if result is None:
            return None, None
        return result.lat, result.lng
    except Exception as e:
        print(f"[geocode] failed for {text!r}: {type(e).__name__}: {e}",
              file=sys.stderr)
        return None, None


# ---------- Ingestion endpoints ----------

@app.post("/extract/form")
def extract_form_endpoint(file: UploadFile = File(...)) -> JSONResponse:
    suffix = Path(file.filename or "").suffix or ".jpg"
    return JSONResponse(_run_pipeline(extract_form, file, suffix))


@app.post("/extract/voice")
def extract_voice_endpoint(file: UploadFile = File(...)) -> JSONResponse:
    suffix = Path(file.filename or "").suffix or ".m4a"
    return JSONResponse(_run_pipeline(extract_voice, file, suffix))


@app.post("/extract/situational")
def extract_situational_endpoint(file: UploadFile = File(...)) -> JSONResponse:
    suffix = Path(file.filename or "").suffix or ".jpg"
    return JSONResponse(_run_pipeline(extract_situational, file, suffix))


# ---------- Registration endpoints ----------

@app.post("/volunteer/register")
def register_volunteer(data: VolunteerRegistration) -> dict:
    """Write a volunteer to /volunteers/{ulid}. Geocodes city for matcher."""
    volunteer_id = f"volunteer_{ULID()}"
    now = datetime.now(timezone.utc)

    lat, lng = _geocode_or_none(f"{data.city}, {data.state}")

    doc = {
        "id": volunteer_id,
        "fullName": data.fullName,
        "email": data.email,
        "phone": data.phone,
        "age": data.age,
        "state": data.state,
        "city": data.city,
        "lat": lat,
        "lng": lng,
        "skills": data.skills,
        "createdAt": now,
        "updatedAt": now,
    }

    try:
        _db.collection("volunteers").document(volunteer_id).set(doc)
    except Exception as e:
        traceback.print_exc(file=sys.stderr)
        raise HTTPException(status_code=500, detail=f"Firestore write failed: {e}")

    return {
        "status": "success",
        "id": volunteer_id,
        "message": f"Volunteer {data.fullName} registered.",
        "geocoded": lat is not None,
    }


@app.post("/ngo/register")
def register_ngo(data: NGORegistration) -> dict:
    """Write an NGO to /ngos/{ulid}. Lands as verificationStatus='pending';
    a coordinator promotes to 'verified' before the NGO's needs feed matcher.
    """
    if len(data.referencePhones) > 2:
        raise HTTPException(
            status_code=400,
            detail="At most 2 reference phone numbers accepted.",
        )

    ngo_id = f"ngo_{ULID()}"
    now = datetime.now(timezone.utc)

    lat, lng = _geocode_or_none(data.operatingRegion)

    doc = {
        "id": ngo_id,
        "name": data.name,
        "registrationType": data.registrationType,
        "registrationId": data.registrationId,
        "operatingRegion": data.operatingRegion,
        "lat": lat,
        "lng": lng,
        "contactName": data.contactName,
        "contactEmail": data.contactEmail,
        "contactPhone": data.contactPhone,
        "referencePhones": data.referencePhones,
        "verificationStatus": "pending",
        "createdAt": now,
        "updatedAt": now,
    }

    try:
        _db.collection("ngos").document(ngo_id).set(doc)
    except Exception as e:
        traceback.print_exc(file=sys.stderr)
        raise HTTPException(status_code=500, detail=f"Firestore write failed: {e}")

    return {
        "status": "success",
        "id": ngo_id,
        "message": f"NGO {data.name} registered. Awaiting verification.",
        "geocoded": lat is not None,
    }
