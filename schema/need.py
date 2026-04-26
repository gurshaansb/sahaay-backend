"""
Need schema — v1.1 (post NGO-interview, pre-kickoff).

This is the single source of truth for what Person 1's pipeline produces
and what Person 2's POST /api/needs endpoint consumes. When the team locks
the schema post-kickoff, edit this file and nothing else.

Pydantic gives us:
  - Runtime validation (crash on malformed output instead of writing garbage)
  - Automatic JSON schema generation (we feed this into Gemini prompts)
  - IDE autocomplete downstream

Changelog:
  v1.3 (2026-04-26):
    - NeedExtraction: added field_validator that drops skills_required values
      not in SKILL_VOCAB. Gemini occasionally invents tags ('medical-support',
      'transportation-aid') despite prompt instructions; matcher reads exact-
      string overlap so out-of-vocab values are dead weight that prevent
      matches. Silent drop. Canonical list also exported as
      schema/skills_vocab.json for matcher + frontend.
  v1.2 (2026-04-26):
    - Location: added `district` (reverse-geocoded admin region, populated
      from lat/lng via Nominatim). Clarified `ward_or_area` docstring as
      form-extracted only (no longer overloaded as district).
  v1.1 (from Kanika's broader NGO research, 2026-04):
    - Need: added `awaiting` enum (donor | volunteer | government_facility |
      verification | external_partner | None). Coordinator-set field for
      surfacing upstream bottlenecks (e.g. government rehab facility delays
      that aren't the NGO's fault). Pipeline never populates this; the
      dashboard does, post-intake.
  v1 (from NGO interview 2026-04):
    - CategoryPrimary: renamed `health` → `medical`; added `rehabilitation`
      (drug/alcohol), `disability_aid` (wheelchairs etc.), `food_ration`
      (acute donations, distinct from structural `food_security`).
    - ExtractedFields: renamed `contact` → `respondent_contact`; added
      `patient_contact_number` (beneficiary when different from reporter),
      `informant_relationship`, `requested_item`, `financial_inability_flag`.
    - Need: added top-level `verification_status` (unverified/verified/
      disputed) — the coordinator gates everything on this before urgency
      matters. Pipeline always writes `unverified`.
  v0 (pre-kickoff initial draft): baseline schema.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator


# ---------- Controlled vocabularies ----------
# Keep these as Enums so Gemini's output is validated, not just parsed.

class Status(str, Enum):
    open = "open"
    assigned = "assigned"
    in_progress = "in_progress"
    resolved = "resolved"
    needs_review = "needs_review"
    archived = "archived"


class SourceType(str, Enum):
    form_image = "form_image"
    voice_note = "voice_note"
    situational_image = "situational_image"
    text_report = "text_report"


class CategoryPrimary(str, Enum):
    # `medical` covers illness/injury/treatment (cancer, hepatitis, pneumonia,
    # accidents). Renamed from `health` after NGO interview — coordinator
    # spoke exclusively in terms of treatment/medical cases, not "health".
    medical = "medical"
    # `rehabilitation` covers drug/alcohol addiction — a distinct workflow
    # (rehab centre referral, parent-initiated) from medical treatment.
    rehabilitation = "rehabilitation"
    # `disability_aid` covers wheelchair/mobility-aid requests. Distinct from
    # medical because the intervention is equipment, not treatment.
    disability_aid = "disability_aid"
    education = "education"
    infrastructure = "infrastructure"
    # `food_security` = structural/chronic (hunger, malnutrition).
    # `food_ration` = acute donation (the flour/aata case). Kept distinct
    # because the matcher response differs — rations are one-off, security
    # needs programmatic support.
    food_security = "food_security"
    food_ration = "food_ration"
    sanitation = "sanitation"
    livelihood = "livelihood"
    safety = "safety"
    social_welfare = "social_welfare"
    other = "other"


# Skills vocabulary — flat list, strings for now. Enum felt heavy here
# because this list will churn the most post-kickoff.
SKILL_VOCAB = [
    "first_aid", "teaching", "driving", "counseling", "translation",
    "data_entry", "manual_labor", "cooking", "childcare", "elderly_care",
    "tech_support", "fundraising",
    "punjabi_speaker", "hindi_speaker", "english_speaker",
]


# ---------- Nested models ----------

class Source(BaseModel):
    type: SourceType
    original_file_ref: str
    captured_by: Optional[str] = None
    captured_at: Optional[datetime] = None
    language_detected: Optional[str] = Field(
        None, description="ISO 639-1 code: 'pa', 'hi', 'en', etc."
    )


class Location(BaseModel):
    lat: Optional[float] = None
    lng: Optional[float] = None
    address_text: Optional[str] = None
    ward_or_area: Optional[str] = Field(
        None,
        description="Form-extracted local label (e.g. 'वार्ड 12'). Verbatim "
                    "from the form, not normalized.",
    )
    district: Optional[str] = Field(
        None,
        description="Administrative district from reverse-geocoding lat/lng "
                    "(e.g. 'Ludhiana'). Populated post-resolve_location, never "
                    "from form text. None if reverse-geocoding fails or no coords.",
    )
    geocoding_confidence: Optional[float] = Field(None, ge=0.0, le=1.0)


class Category(BaseModel):
    primary: CategoryPrimary
    secondary: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    classification_confidence: float = Field(..., ge=0.0, le=1.0)


class Urgency(BaseModel):
    score: int = Field(..., ge=1, le=10)
    rationale: str


class ExtractedFields(BaseModel):
    """Structured form fields. All optional — only populated if present on the form.

    Text-bearing fields come in pairs: `_original` preserves the native script
    (for records, human review, and demo), `_english` is the normalized English
    form (for dashboards, embeddings, and downstream matching). Number and
    contact fields are language-agnostic and have no pair.

    Informant vs. beneficiary:
        The respondent (who filled/signed the form) is often NOT the person
        in need — cases are frequently initiated by parents, neighbours, or
        relatives of the beneficiary. `respondent_contact` is the reporter's
        phone; `patient_contact_number` is the beneficiary's, when distinct.
        `informant_relationship` captures the reporter's relationship to the
        beneficiary (e.g., "parent", "neighbour", "self").
    """
    respondent_name_original: Optional[str] = Field(
        None, description="Name exactly as written on the form, in original script"
    )
    respondent_name_english: Optional[str] = Field(
        None, description="Transliteration of the name to Latin script"
    )
    household_size: Optional[int] = None
    primary_concern_original: Optional[str] = Field(
        None, description="Concern verbatim in the form's original language"
    )
    primary_concern_english: Optional[str] = Field(
        None, description="English translation/summary of the concern"
    )
    affected_persons: Optional[int] = None
    respondent_contact: Optional[str] = Field(
        None,
        description="Phone number of the person filling/signing the form. "
                    "May be the same as patient_contact_number if respondent is the beneficiary.",
    )
    patient_contact_number: Optional[str] = Field(
        None,
        description="Phone number of the beneficiary if different from respondent. "
                    "NGOs share this directly with donors for support.",
    )
    informant_relationship: Optional[str] = Field(
        None,
        description="Reporter's relationship to the beneficiary, e.g. "
                    "'parent', 'neighbour', 'relative', 'self'. Free text.",
    )
    requested_item: Optional[str] = Field(
        None,
        description="Specific item or service being requested, finer-grained "
                    "than category. E.g. 'electric wheelchair', '25kg flour', "
                    "'cancer treatment funding'.",
    )
    financial_inability_flag: Optional[bool] = Field(
        None,
        description="True if the form or concern indicates the beneficiary "
                    "cannot financially afford the required help. Derived from "
                    "phrases like 'not financially strong enough'.",
    )


class Content(BaseModel):
    summary: str = Field(..., description="One-sentence summary in English")
    extracted_fields: ExtractedFields = Field(default_factory=ExtractedFields)
    raw_text: str = Field(..., description="Full OCR/transcription in original language")
    original_language: str


class TimeSensitivity(BaseModel):
    needed_by: Optional[datetime] = None
    recurring: bool = False


class Confidence(BaseModel):
    overall: float = Field(..., ge=0.0, le=1.0)
    extraction: float = Field(..., ge=0.0, le=1.0)
    classification: float = Field(..., ge=0.0, le=1.0)
    geocoding: Optional[float] = Field(None, ge=0.0, le=1.0)


class Review(BaseModel):
    needs_human_review: bool = False
    review_reasons: list[str] = Field(default_factory=list)
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[datetime] = None


class Provenance(BaseModel):
    pipeline_version: str
    gemini_model: str
    prompt_version: str
    processing_duration_ms: int


class Assignment(BaseModel):
    assigned_volunteer_id: Optional[str] = None
    assigned_at: Optional[datetime] = None
    completion_status: Optional[str] = None


# ---------- Top-level Need ----------

class Need(BaseModel):
    id: str
    created_at: datetime
    updated_at: datetime
    status: Status = Status.open
    # Verification gate. The NGO coordinator does not trust urgency until the
    # case is verified as genuine — fake beneficiaries were the #1 pain point
    # raised in the interview. Person 2's matcher should treat this as a
    # filter, not just a ranking input: `unverified` Needs should not be
    # matched to volunteers without an explicit override.
    #
    # The pipeline always writes `unverified`. A human moves it to `verified`
    # (after fieldwork/phone-check) or `disputed` (concerns raised about
    # authenticity) via the coordinator dashboard.
    verification_status: Literal["unverified", "verified", "disputed"] = "unverified"
    # Bottleneck signal. Populated by the coordinator dashboard when a Need
    # is delayed waiting on something the NGO doesn't control — most commonly
    # government rehabilitation facilities (Kanika's research surfaced these
    # as a major source of multi-week delays for drug-addiction cases).
    #
    # Distinct from `status` because the case is still active and the NGO
    # has done their part — the delay is upstream. Lets the dashboard show
    # "delayed, not stalled, not NGO's fault" and lets donors see honest
    # reasons for slow resolution.
    #
    # `None` means no external blocker. Pipeline never sets this — it's a
    # post-intake field set by the coordinator after attempting to action
    # the case.
    awaiting: Optional[Literal[
        "donor",
        "volunteer",
        "government_facility",
        "verification",
        "external_partner",
    ]] = None
    source: Source
    location: Location
    category: Category
    urgency: Urgency
    content: Content
    skills_required: list[str] = Field(default_factory=list)
    time_sensitivity: TimeSensitivity = Field(default_factory=TimeSensitivity)
    confidence: Confidence
    review: Review = Field(default_factory=Review)
    provenance: Provenance
    assignment: Assignment = Field(default_factory=Assignment)


# ---------- The subset Gemini produces ----------
# Gemini doesn't generate ids, timestamps, or provenance — we add those
# in the pipeline wrapper. It produces the "intelligence" fields only.
# Keeping this separate prevents prompt drift when we add wrapper fields.

class NeedExtraction(BaseModel):
    """What Gemini returns. Pipeline code wraps this into a full Need."""
    location: Location
    category: Category
    urgency: Urgency
    content: Content
    skills_required: list[str]
    time_sensitivity: TimeSensitivity
    confidence_extraction: float = Field(..., ge=0.0, le=1.0)
    language_detected: str

    @field_validator("skills_required")
    @classmethod
    def filter_to_vocab(cls, v: list[str]) -> list[str]:
        """Drop skills not in SKILL_VOCAB.

        Gemini occasionally invents tags like 'medical-support' or
        'transportation-aid' despite the prompt's "stay within this vocab"
        rule. The matcher reads exact-string overlap, so any out-of-vocab
        skill is dead weight that lowers match probability without
        contributing signal.

        Silent drop is acceptable here: the prompt did its job for valid
        skills, and a downstream review of skills_required against
        primary_concern_english will catch cases where filtering left the
        list too sparse.
        """
        return [s for s in v if s in SKILL_VOCAB]
