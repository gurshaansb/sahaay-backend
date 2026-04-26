"""
Form-image pipeline v0.1.

Image of NGO survey form → validated Need JSON → written to output/.

Architecture:
    1. Read image bytes + extraction prompt.
    2. Call Gemini with structured-output mode (responseSchema enforces JSON).
    3. Validate against NeedExtraction Pydantic model. Crash on bad output.
    4. Wrap into full Need (add id, timestamps, provenance, compute confidence).
    5. Apply needs_human_review rule.
    6. Write to output/<id>.json.

Why structured-output mode (responseSchema) instead of "return JSON" in the prompt:
    - Gemini guarantees valid JSON matching the schema. No json.loads() failures.
    - Removes the entire class of "model returned markdown fences" bugs.
    - The prompt still tells the model what to put in each field; the schema
      tells the API what shape to enforce.

Usage:
    export GOOGLE_API_KEY=...
    python -m pipeline.extract_form samples/hindi_form_01.jpg
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from google.genai import types
from pydantic import ValidationError
from ulid import ULID

from config.ngo_fallback import (
    NGO_FALLBACK_CONFIDENCE,
    NGO_FALLBACK_LABEL,
    NGO_FALLBACK_LAT,
    NGO_FALLBACK_LNG,
)
from pipeline.gemini_client import GenerationResult, generate_with_fallback
from pipeline.geo import resolve_location
from schema.need import (
    Assignment,
    Confidence,
    Need,
    NeedExtraction,
    Provenance,
    Review,
    Source,
    SourceType,
    Status,
)


# ---------- Constants ----------

PIPELINE_VERSION = "v0.1"
PROMPT_VERSION = "extract_form_v6"
REVIEW_THRESHOLD = 0.6  # If overall confidence < this, flag for human review.

PROMPT_PATH = Path(__file__).parent.parent / "prompts" / f"{PROMPT_VERSION}.md"
OUTPUT_DIR = Path(__file__).parent.parent / "output"


# ---------- Pipeline ----------

def load_prompt() -> str:
    """Read the form-extraction prompt from disk.

    Prompts live as markdown files so they're diffable and reviewable like
    any other source file. Pipeline reads them at runtime and appends a
    runtime context block so the model knows what 'now' means for relative
    date phrases like "within a week".
    """
    if not PROMPT_PATH.exists():
        sys.exit(f"Prompt file missing: {PROMPT_PATH}")
    base_prompt = PROMPT_PATH.read_text(encoding="utf-8")
    now_iso = datetime.now(timezone.utc).isoformat()
    runtime_context = f"\n\n---\n\n## Runtime context\n\nCurrent time (for computing `needed_by` from relative phrases): `{now_iso}`\n"
    return base_prompt + runtime_context


def call_gemini(image_bytes: bytes, mime: str, prompt: str) -> tuple[dict, GenerationResult]:
    """Call Gemini with image + prompt, return (parsed JSON, generation result).

    Uses structured-output mode (response_schema) to guarantee well-formed JSON
    matching our NeedExtraction model. No string parsing, no markdown stripping.

    Model selection and retry logic live in pipeline.gemini_client. By default
    Flash is the primary; on retry exhaustion we fall back to Flash-Lite.
    The returned GenerationResult tells the caller which model actually ran
    and whether fallback fired (so wrap_extraction can flag it for review).
    """
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=NeedExtraction,
        # temperature=0 would be deterministic but Gemini's structured-output
        # mode is reliable enough that we leave it default. Worth revisiting
        # if we see field-by-field flakiness across re-runs.
    )

    result = generate_with_fallback(
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type=mime),
            prompt,
        ],
        config=config,
    )

    # response.text is guaranteed valid JSON when response_schema is set.
    return json.loads(result.response.text), result


def wrap_extraction(
    extraction: NeedExtraction,
    image_path: Path,
    gen_result: GenerationResult,
) -> Need:
    """Wrap Gemini's extraction into a full Need record.

    Adds: id, timestamps, source provenance, overall confidence, review flags,
    and resolved lat/lng (via EXIF or geocoding).

    Confidence calculation rule:
        overall = min(extraction, classification, geocoding-or-1.0)
        Conservative: a single weak signal flags the whole record.
        If geocoding produced a confidence, include it. Otherwise exclude.

    Model fallback:
        If gen_result.used_fallback_model is true, the primary model 503'd
        out and the (lower-quality) fallback produced this output. We've
        seen Flash-Lite hallucinate proper nouns on Indic-script forms, so
        any fallback-produced record is force-flagged for human review
        regardless of self-reported confidence.
    """
    now = datetime.now(timezone.utc)

    # --- Resolve geo: EXIF first, geocoding fallback ---
    # Mutate a copy of Gemini's location object with the result. Gemini leaves
    # lat/lng as null per the prompt; we fill them in here.
    geo_result = resolve_location(image_path, extraction.location.address_text)
    location = extraction.location.model_copy()
    geocoding_confidence: float | None = None
    geo_source: str | None = None
    if geo_result is not None:
        location.lat = geo_result.lat
        location.lng = geo_result.lng
        location.district = geo_result.district
        geo_source = geo_result.source
        geocoding_confidence = geo_result.confidence
        location.geocoding_confidence = geocoding_confidence
    else:
        # Coarse fallback: use NGO coordinates so the matcher always has
        # numbers to work with. See config/ngo_fallback.py for rationale.
        location.lat = NGO_FALLBACK_LAT
        location.lng = NGO_FALLBACK_LNG
        geo_source = NGO_FALLBACK_LABEL
        geocoding_confidence = NGO_FALLBACK_CONFIDENCE
        location.geocoding_confidence = geocoding_confidence
        # district stays None on fallback — we don't fake it from NGO coords.

    # --- Confidence calc ---
    conf_inputs = [
        extraction.confidence_extraction,
        extraction.category.classification_confidence,
    ]
    if geocoding_confidence is not None:
        conf_inputs.append(geocoding_confidence)
    overall_confidence = min(conf_inputs)

    # --- Review flags ---
    needs_review = overall_confidence < REVIEW_THRESHOLD
    review_reasons: list[str] = []
    if extraction.confidence_extraction < REVIEW_THRESHOLD:
        review_reasons.append(f"low_extraction_confidence:{extraction.confidence_extraction:.2f}")
    if extraction.category.classification_confidence < REVIEW_THRESHOLD:
        review_reasons.append(
            f"low_classification_confidence:{extraction.category.classification_confidence:.2f}"
        )
    if geocoding_confidence is not None and geocoding_confidence < REVIEW_THRESHOLD:
        review_reasons.append(f"low_geocoding_confidence:{geocoding_confidence:.2f}")
    if geo_result is None:
        # Location couldn't be resolved from EXIF or geocoding; we applied
        # the NGO coarse fallback above. Flag loudly so a human can tag the
        # real location before matching is trusted.
        needs_review = True
        review_reasons.append("location_fallback_to_ngo")
    if "[?]" in extraction.content.raw_text:
        needs_review = True
        review_reasons.append("illegible_chars_in_transcription")
    if gen_result.used_fallback_model:
        # Primary model failed; fallback (Flash-Lite) produced this. Force
        # human review — Flash-Lite has demonstrably hallucinated proper
        # nouns on Indic-script content. Self-reported confidence from
        # Flash-Lite is unreliable across the model gap.
        needs_review = True
        review_reasons.append(
            f"used_fallback_model:{gen_result.model_used}"
        )

    return Need(
        id=f"need_{ULID()}",
        created_at=now,
        updated_at=now,
        status=Status.needs_review if needs_review else Status.open,
        source=Source(
            type=SourceType.form_image,
            original_file_ref=str(image_path.resolve()),
            captured_at=now,
            language_detected=extraction.language_detected,
        ),
        location=location,
        category=extraction.category,
        urgency=extraction.urgency,
        content=extraction.content,
        skills_required=extraction.skills_required,
        time_sensitivity=extraction.time_sensitivity,
        confidence=Confidence(
            overall=overall_confidence,
            extraction=extraction.confidence_extraction,
            classification=extraction.category.classification_confidence,
            geocoding=geocoding_confidence,
        ),
        review=Review(
            needs_human_review=needs_review,
            review_reasons=review_reasons,
        ),
        provenance=Provenance(
            pipeline_version=PIPELINE_VERSION,
            gemini_model=gen_result.model_used,
            prompt_version=PROMPT_VERSION,
            processing_duration_ms=gen_result.duration_ms,
        ),
        assignment=Assignment(),
    )


def write_output(need: Need) -> Path:
    """Write Need JSON to output/<id>.json."""
    OUTPUT_DIR.mkdir(exist_ok=True)
    out_path = OUTPUT_DIR / f"{need.id}.json"
    # mode='json' ensures datetimes serialize as ISO strings, enums as values.
    out_path.write_text(
        json.dumps(need.model_dump(mode="json"), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return out_path


def extract_form(image_path: Path) -> Need:
    """End-to-end: image path → validated Need.

    Model selection (primary + fallback) is configured via environment
    variables; see pipeline.gemini_client for details.
    """
    if not image_path.exists():
        sys.exit(f"Image not found: {image_path}")

    suffix = image_path.suffix.lower()
    mime = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }.get(suffix)
    if mime is None:
        sys.exit(f"Unsupported image format: {suffix}")

    image_bytes = image_path.read_bytes()
    prompt = load_prompt()

    print(f"extracting {image_path.name} ({len(image_bytes)} bytes)...")
    raw, gen_result = call_gemini(image_bytes, mime, prompt)
    print(f"  Gemini returned in {gen_result.duration_ms}ms "
          f"(model: {gen_result.model_used}"
          f"{', via fallback' if gen_result.used_fallback_model else ''})")

    try:
        extraction = NeedExtraction.model_validate(raw)
    except ValidationError as e:
        # If the schema enforcement on Google's side is working, this should
        # never fire. If it does, log the raw and crash loudly so we can
        # tighten the prompt or the schema.
        print("VALIDATION FAILED. Raw response:", file=sys.stderr)
        print(json.dumps(raw, indent=2, ensure_ascii=False), file=sys.stderr)
        raise

    need = wrap_extraction(extraction, image_path, gen_result)
    out_path = write_output(need)

    print(f"  wrote {out_path}")
    print(f"  overall confidence: {need.confidence.overall:.2f}")
    print(f"  needs human review: {need.review.needs_human_review}")
    if need.review.review_reasons:
        print(f"  reasons: {', '.join(need.review.review_reasons)}")

    return need


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python -m pipeline.extract_form <image_path>")
    extract_form(Path(sys.argv[1]))
