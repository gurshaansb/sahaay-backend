"""
Firestore adapter — translates our internal Need into Person 2's wire format.

Why this file exists:
    Our pipeline produces a strongly-typed Need (Pydantic). Person 2's
    Firestore schema is different — different field names, different scales,
    missing fields, extra required fields. Instead of contorting our
    pipeline to match, we translate at the edge.

    If Person 2's schema changes (it will), only this file changes.

Design principles:
    - Pure function: Need in, dict out. No I/O, no side effects.
    - Losing information is flagged, not silent. If we can't map a field,
      we put it under `metadata.*` so the data survives the round-trip.
    - Person 2's mandatory fields are explicit: lat, lng, urgencyScore,
      skillsRequired, ngoId, district, status. We fail loudly if any is
      missing or un-mappable.
"""

from __future__ import annotations

from typing import Any

from schema.need import Need


# ---------- Constants ----------

# Person 2's schema only allows these categories. Ours has more.
# Anything not in this map falls back to "other" with a flag in metadata.
#
# Mappings that LOSE information (e.g. disability_aid → health) are still
# flagged via `categoryDowngraded: true` in metadata, so Person 2's
# dashboard can surface the original category for human review.
CATEGORY_MAP = {
    "medical": "health",            # renamed from `health` in schema v1
    "rehabilitation": "health",     # addiction treatment — closest fit
    "disability_aid": "health",     # equipment needs — closest fit, lossy
    "education": "education",
    "infrastructure": "infrastructure",
    "food_security": "food_security",
    "food_ration": "food_security", # acute rations → closest fit, lossy
    "sanitation": "water",          # closest fit; sanitation has no dedicated category
    "livelihood": "other",
    "safety": "other",
    "social_welfare": "other",
    "other": "other",
}

# Our source types → theirs
SOURCE_TYPE_MAP = {
    "form_image": "photo",
    "voice_note": "voice",
    "situational_image": "photo",
    "text_report": "manual",
}

# Our skills vocabulary mixes actual skills ("driving") with language tags
# ("hindi_speaker"). Person 2's schema separates them — skills vs languages.
# We split on the "_speaker" suffix.
LANGUAGE_SKILLS = {"punjabi_speaker", "hindi_speaker", "english_speaker"}
LANGUAGE_CODE_MAP = {
    "punjabi_speaker": "punjabi",
    "hindi_speaker": "hindi",
    "english_speaker": "english",
    "pa": "punjabi",
    "hi": "hindi",
    "en": "english",
}


# ---------- Helpers ----------

def _clamp_urgency(score: int) -> int:
    """Urgency is 1-10 in both our schema and Person 2's. Clamp defensively
    in case the model ever returns out-of-range."""
    return max(1, min(10, score))


def _split_skills_and_languages(our_skills: list[str]) -> tuple[list[str], list[str]]:
    """Separate actual skills from language tags. Strip '_speaker' suffix."""
    skills: list[str] = []
    languages: list[str] = []
    for s in our_skills:
        if s in LANGUAGE_SKILLS:
            languages.append(LANGUAGE_CODE_MAP[s])
        else:
            # Remap some names: "first_aid" → "first-aid" style if they use hyphens.
            # Person 2's example used "first-aid" — using hyphens for consistency.
            skills.append(s.replace("_", "-"))
    return skills, languages


def _language_from_detected(language_detected: str | None) -> list[str]:
    """If skills_required had no language tag, fall back to language_detected."""
    if language_detected and language_detected in LANGUAGE_CODE_MAP:
        return [LANGUAGE_CODE_MAP[language_detected]]
    return []


def _review_reasons_to_field_names(reasons: list[str]) -> list[str]:
    """Our review_reasons are codes like 'low_extraction_confidence:0.50'.
    Person 2's fieldsNeedingReview expects field names. Best effort mapping.
    """
    out: list[str] = []
    for r in reasons:
        if r.startswith("low_extraction_confidence"):
            out.append("description")
        elif r.startswith("low_classification_confidence"):
            out.append("category")
        elif r == "illegible_chars_in_transcription":
            out.append("description")
        else:
            out.append(r)  # pass through; better than dropping
    return out


# ---------- The adapter ----------

def need_to_firestore_dict(
    need: Need,
    *,
    ngo_id: str,
    field_worker_id: str = "pipeline_auto",
    source_url: str = "",
    district: str | None = None,
    state: str | None = None,
    estimated_duration: str = "unspecified",
) -> dict[str, Any]:
    """Translate a Need into a Firestore-ready dict for /needs/{needId}.

    Args that Person 2 requires but our pipeline doesn't infer:
        ngo_id: Which NGO this belongs to. Mandatory.
        field_worker_id: Who captured this. Defaults to a pipeline sentinel.
        source_url: Cloud Storage URL of the original image. Empty string if
            we haven't uploaded yet (dry-run).
        district: City/district. If not provided, pulled from ward_or_area.
        state: State. Pipeline can't infer this from a handwritten form;
            caller must provide based on NGO's operational region.
        estimated_duration: Not produced by our pipeline yet. Placeholder.

    Returns a flat dict matching Person 2's /needs schema, plus a `metadata`
    field preserving our extra data (raw_text, _original pairs, needed_by)
    for when Person 2 agrees to extend the schema.
    """
    # --- Category (lossy: some of ours have no exact home) ---
    their_category = CATEGORY_MAP.get(need.category.primary.value, "other")
    # Flag any lossy mapping — including disability_aid → health, which isn't
    # "other" but still loses the specificity of the request.
    category_downgrade = their_category != need.category.primary.value

    # --- Skills / languages split ---
    skills, languages = _split_skills_and_languages(need.skills_required)
    if not languages:
        languages = _language_from_detected(need.source.language_detected)

    # --- Location — district fallback chain ---
    resolved_district = district or need.location.ward_or_area or "unknown"
    resolved_state = state or "unknown"

    # --- Status translation ---
    # Their schema allows: open | assigned | resolved | needs_review
    # Ours adds: in_progress | archived. Collapse to closest fit.
    our_status = need.status.value
    if our_status in ("open", "assigned", "resolved", "needs_review"):
        their_status = our_status
    elif our_status == "in_progress":
        their_status = "assigned"
    else:  # archived, anything else
        their_status = "resolved"

    # --- Build the payload ---
    doc: dict[str, Any] = {
        # Core
        "needId": need.id,  # Person 2's schema says "auto-generated" but we
                            # pass our ULID. If they want auto-gen, they can
                            # ignore this on write and use their own.
        "status": their_status,
        # Verification gate. The NGO coordinator does not trust urgency until
        # the case is verified as genuine — fake beneficiaries were the #1
        # pain point from the NGO interview. Person 2's matcher should treat
        # this as a filter: `unverified` Needs should not surface to volunteers
        # without an explicit override.
        #
        # Pipeline always writes `unverified`. Human review (via coordinator
        # dashboard) moves it to `verified` or `disputed`.
        "verificationStatus": need.verification_status,
        # Bottleneck signal. Set by the coordinator dashboard when a Need is
        # delayed waiting on something the NGO doesn't control (most commonly
        # `government_facility` for drug-rehab cases). Pipeline never populates
        # this. None = no external blocker. The matcher can ignore this; it's
        # primarily for the coordinator dashboard and donor-facing transparency.
        "awaiting": need.awaiting,

        # Location — leave lat/lng as null when we have no coordinates.
        # Person 2's backend detects null and geocodes from address_text.
        # Do NOT use 0.0 as sentinel — that's a valid coordinate (Gulf of Guinea).
        "location": {
            "address": need.location.address_text or "",
            "lat": need.location.lat,
            "lng": need.location.lng,
            "district": resolved_district,
            "state": resolved_state,
            # geohash computed by Person 2's backend after geocoding.
        },

        # Classification
        "category": their_category,
        "urgencyScore": _clamp_urgency(need.urgency.score),
        "title": need.content.summary,
        "description": (
            need.content.extracted_fields.primary_concern_english
            or need.content.summary
        ),

        # Skills / requirements
        "skillsRequired": skills,
        "languages": languages,
        "estimatedDuration": estimated_duration,

        # Source
        "sourceType": SOURCE_TYPE_MAP.get(need.source.type.value, "manual"),
        "sourceUrl": source_url,
        "extractionConfidence": need.confidence.overall,
        "fieldsNeedingReview": _review_reasons_to_field_names(need.review.review_reasons),

        # NGO
        "reportedBy": field_worker_id,
        "ngoId": ngo_id,
        "assignedVolunteerId": None,

        # Timestamps — Firestore SDK will accept these as datetime objects
        # and store as Timestamp. Our pipeline already produces datetimes.
        "createdAt": need.created_at,
        "updatedAt": need.updated_at,
        "assignedAt": None,

        # --- Metadata subfield: extra data Person 2's schema doesn't model ---
        # Firestore is schemaless — these extra fields don't break their
        # matching engine; their queries simply don't read them.
        "metadata": {
            "pipelineVersion": need.provenance.pipeline_version,
            "promptVersion": need.provenance.prompt_version,
            "geminiModel": need.provenance.gemini_model,
            "processingDurationMs": need.provenance.processing_duration_ms,
            "rawText": need.content.raw_text,
            "contentOriginal": {
                "respondentName": need.content.extracted_fields.respondent_name_original,
                "respondentNameEnglish": need.content.extracted_fields.respondent_name_english,
                "primaryConcernOriginal": need.content.extracted_fields.primary_concern_original,
                "primaryConcernEnglish": need.content.extracted_fields.primary_concern_english,
                "respondentContact": need.content.extracted_fields.respondent_contact,
                "patientContactNumber": need.content.extracted_fields.patient_contact_number,
                "informantRelationship": need.content.extracted_fields.informant_relationship,
                "requestedItem": need.content.extracted_fields.requested_item,
                "financialInabilityFlag": need.content.extracted_fields.financial_inability_flag,
                "householdSize": need.content.extracted_fields.household_size,
                "affectedPersons": need.content.extracted_fields.affected_persons,
            },
            "neededBy": need.time_sensitivity.needed_by,
            "recurring": need.time_sensitivity.recurring,
            "languageDetected": need.source.language_detected,
            "urgencyRationale": need.urgency.rationale,
            "categoryDowngraded": category_downgrade,
            "originalCategoryPrimary": need.category.primary.value,
            "originalCategorySecondary": need.category.secondary,
            "categoryTags": need.category.tags,
            "confidenceBreakdown": {
                "extraction": need.confidence.extraction,
                "classification": need.confidence.classification,
                "geocoding": need.confidence.geocoding,
            },
        },
    }

    return doc


def validate_mandatory_fields(doc: dict[str, Any]) -> list[str]:
    """Check Person 2's mandatory fields. Returns list of missing/invalid fields.

    Note: lat/lng being null is NOT an error — Person 2's backend geocodes from
    address_text when they're null. But address_text must be present.
    """
    missing: list[str] = []

    loc = doc.get("location", {})
    if not loc.get("address"):
        missing.append("location.address (needed for geocoding)")
    if not loc.get("district") or loc.get("district") == "unknown":
        missing.append("location.district")

    if not doc.get("urgencyScore"):
        missing.append("urgencyScore")
    if not isinstance(doc.get("skillsRequired"), list):
        missing.append("skillsRequired")
    if not doc.get("ngoId") or doc.get("ngoId") == "ngo_default":
        missing.append("ngoId (still using default sentinel)")
    if doc.get("status") != "open":
        missing.append("status (should be 'open' on first write)")

    return missing
