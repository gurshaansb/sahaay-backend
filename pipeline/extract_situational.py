"""
Situational image pipeline v0.1.

Photo of a community-level situation (broken water pump, damaged structure,
visible distress)
    → validated Need JSON
    → written to output/.

Architecture mirrors extract_form.py and extract_voice.py:
    1. Read image bytes + extraction prompt.
    2. Call Gemini (via shared gemini_client) with structured-output mode.
       Gemini both *describes the visual scene* and extracts inferred fields.
       The visual description goes into `content.raw_text` (analogous to
       OCR text for forms or transcription for voice).
    3. Validate against NeedExtraction.
    4. Wrap into Need (id, timestamps, provenance, EXIF-or-geocoding).
    5. Apply review flags.
    6. Write to output/<id>.json.

Key differences from extract_form:
    - SourceType.situational_image, not form_image.
    - Most ExtractedFields are expected to be null (photos don't carry
      personal data) — this is correct, not a bug.
    - The unclear-content review reason is `unclear_visuals_in_description`
      rather than `illegible_chars_in_transcription`.

Same as extract_form for EXIF: photos taken on a phone usually have GPS,
so we still try EXIF first, then geocoding fallback, then NGO coarse.

Usage:
    export GOOGLE_API_KEY=...
    python -m pipeline.extract_situational samples/broken_pump_01.jpg
"""

from __future__ import annotations

import json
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
PROMPT_VERSION = "extract_situational_v6"
REVIEW_THRESHOLD = 0.6  # If overall confidence < this, flag for human review.

PROMPT_PATH = Path(__file__).parent.parent / "prompts" / f"{PROMPT_VERSION}.md"
OUTPUT_DIR = Path(__file__).parent.parent / "output"

SUPPORTED_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


# ---------- Pipeline ----------

def load_prompt() -> str:
    """Read the situational-extraction prompt from disk."""
    if not PROMPT_PATH.exists():
        sys.exit(f"Prompt file missing: {PROMPT_PATH}")
    base_prompt = PROMPT_PATH.read_text(encoding="utf-8")
    now_iso = datetime.now(timezone.utc).isoformat()
    runtime_context = (
        f"\n\n---\n\n## Runtime context\n\n"
        f"Current time (for computing `needed_by` from relative phrases): "
        f"`{now_iso}`\n"
    )
    return base_prompt + runtime_context


def call_gemini(image_bytes: bytes, mime: str, prompt: str) -> tuple[dict, GenerationResult]:
    """Call Gemini with image + situational prompt. Returns (parsed JSON, generation result).

    Same shape as extract_form.call_gemini. Uses structured-output mode
    against NeedExtraction; model selection and retry live in
    pipeline.gemini_client.
    """
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=NeedExtraction,
    )

    result = generate_with_fallback(
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type=mime),
            prompt,
        ],
        config=config,
    )

    return json.loads(result.response.text), result


def wrap_extraction(
    extraction: NeedExtraction,
    image_path: Path,
    gen_result: GenerationResult,
) -> Need:
    """Wrap NeedExtraction into a full Need.

    Identical confidence/review logic to extract_form, with two differences:
      - Source type is `situational_image`.
      - `[?]` markers in raw_text trigger `unclear_visuals_in_description`
        rather than the form pipeline's `illegible_chars_in_transcription`.
    """
    now = datetime.now(timezone.utc)

    # --- Resolve geo: EXIF first, geocoding fallback (same as form pipeline) ---
    geo_result = resolve_location(image_path, extraction.location.address_text)
    location = extraction.location.model_copy()
    geocoding_confidence: float | None = None
    if geo_result is not None:
        location.lat = geo_result.lat
        location.lng = geo_result.lng
        location.district = geo_result.district
        geocoding_confidence = geo_result.confidence
        location.geocoding_confidence = geocoding_confidence
    else:
        location.lat = NGO_FALLBACK_LAT
        location.lng = NGO_FALLBACK_LNG
        geocoding_confidence = NGO_FALLBACK_CONFIDENCE
        location.geocoding_confidence = geocoding_confidence
        # district stays None on fallback.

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
        review_reasons.append(
            f"low_extraction_confidence:{extraction.confidence_extraction:.2f}"
        )
    if extraction.category.classification_confidence < REVIEW_THRESHOLD:
        review_reasons.append(
            f"low_classification_confidence:"
            f"{extraction.category.classification_confidence:.2f}"
        )
    if geocoding_confidence is not None and geocoding_confidence < REVIEW_THRESHOLD:
        review_reasons.append(f"low_geocoding_confidence:{geocoding_confidence:.2f}")
    if geo_result is None:
        needs_review = True
        review_reasons.append("location_fallback_to_ngo")
    if "[?]" in extraction.content.raw_text:
        needs_review = True
        review_reasons.append("unclear_visuals_in_description")
    if gen_result.used_fallback_model:
        needs_review = True
        review_reasons.append(f"used_fallback_model:{gen_result.model_used}")

    return Need(
        id=f"need_{ULID()}",
        created_at=now,
        updated_at=now,
        status=Status.needs_review if needs_review else Status.open,
        source=Source(
            type=SourceType.situational_image,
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
    out_path.write_text(
        json.dumps(need.model_dump(mode="json"), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return out_path


def extract_situational(image_path: Path) -> Need:
    """End-to-end: situational photo → validated Need.

    Model selection (primary + fallback) is configured via environment
    variables; see pipeline.gemini_client.
    """
    if not image_path.exists():
        sys.exit(f"Image not found: {image_path}")

    mime = SUPPORTED_MIME.get(image_path.suffix.lower())
    if mime is None:
        sys.exit(
            f"Unsupported image format: {image_path.suffix}\n"
            f"Supported: {', '.join(sorted(SUPPORTED_MIME.keys()))}"
        )

    image_bytes = image_path.read_bytes()
    prompt = load_prompt()

    print(f"extracting (situational) {image_path.name} ({len(image_bytes)} bytes)...")
    raw, gen_result = call_gemini(image_bytes, mime, prompt)
    print(
        f"  Gemini returned in {gen_result.duration_ms}ms "
        f"(model: {gen_result.model_used}"
        f"{', via fallback' if gen_result.used_fallback_model else ''})"
    )

    try:
        extraction = NeedExtraction.model_validate(raw)
    except ValidationError:
        print("VALIDATION FAILED. Raw response:", file=sys.stderr)
        print(json.dumps(raw, indent=2, ensure_ascii=False), file=sys.stderr)
        raise

    need = wrap_extraction(extraction, image_path, gen_result)
    out_path = write_output(need)

    print(f"  wrote {out_path}")
    print(f"  category: {need.category.primary.value}")
    print(f"  overall confidence: {need.confidence.overall:.2f}")
    print(f"  needs human review: {need.review.needs_human_review}")
    if need.review.review_reasons:
        print(f"  reasons: {', '.join(need.review.review_reasons)}")

    return need


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python -m pipeline.extract_situational <image_path>")
    extract_situational(Path(sys.argv[1]))
