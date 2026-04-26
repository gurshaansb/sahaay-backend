"""
Voice-to-Need pipeline v0.1.

Audio recording of a field worker reporting a community need
    → validated Need JSON
    → written to output/.

Architecture mirrors extract_form.py:
    1. Read audio bytes + extraction prompt.
    2. Call Gemini (via shared gemini_client) with structured-output mode.
       Gemini both transcribes AND extracts in one pass — `raw_text` holds
       the transcription, structured fields hold the extraction.
    3. Validate against NeedExtraction.
    4. Wrap into Need (id, timestamps, provenance, geocoding-or-NGO-fallback).
    5. Apply review flags.
    6. Write to output/<id>.json.

Why one Gemini call instead of two (transcribe-then-extract):
    - Two calls double latency and cost.
    - Gemini handles audio + JSON-schema output natively. We don't need to
      route through text as an intermediate format.
    - Transcript is preserved in `content.raw_text` either way; the value
      of a separate transcribe step is observability, which the structured
      output already provides.

Why no EXIF GPS step (unlike form pipeline):
    - Audio files don't have geo metadata. Voice Needs always go through
      the address_text → geocoding → NGO-fallback path.

Usage:
    export GOOGLE_API_KEY=...
    python -m pipeline.extract_voice samples/voice_note_01.m4a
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
from pipeline.transcribe_audio import AUDIO_MIME  # reuse the supported-format dict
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
PROMPT_VERSION = "extract_voice_v6"
REVIEW_THRESHOLD = 0.6  # If overall confidence < this, flag for human review.

PROMPT_PATH = Path(__file__).parent.parent / "prompts" / f"{PROMPT_VERSION}.md"
OUTPUT_DIR = Path(__file__).parent.parent / "output"

# Audio files larger than this risk hitting Gemini's inline upload limit (20MB).
# For ingestion voice notes (typically <2 min), this should never trigger;
# the field worker app should chunk longer recordings before sending.
INLINE_UPLOAD_WARN_MB = 18.0


# ---------- Pipeline ----------

def load_prompt() -> str:
    """Read the voice-extraction prompt from disk and append runtime context."""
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


def call_gemini(audio_bytes: bytes, mime: str, prompt: str) -> tuple[dict, GenerationResult]:
    """Call Gemini with audio + prompt. Returns (parsed JSON, generation result).

    Uses structured-output mode (response_schema) to guarantee JSON matching
    NeedExtraction. Model selection (Flash primary, Flash-Lite fallback) and
    retry config live in pipeline.gemini_client.
    """
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=NeedExtraction,
    )

    result = generate_with_fallback(
        contents=[
            types.Part.from_bytes(data=audio_bytes, mime_type=mime),
            prompt,
        ],
        config=config,
    )

    return json.loads(result.response.text), result


def wrap_extraction(
    extraction: NeedExtraction,
    audio_path: Path,
    gen_result: GenerationResult,
) -> Need:
    """Wrap the extracted NeedExtraction into a full Need record.

    Differences from extract_form.wrap_extraction:
        - Source type is `voice_note`, not `form_image`.
        - No EXIF path — audio has no GPS metadata. Always goes through
          geocoding → NGO-fallback for location resolution.

    Confidence and review-flag logic is the same as the form pipeline:
        overall = min(extraction, classification, geocoding-or-1.0)
        Fallback model fires force-flag for review.
    """
    now = datetime.now(timezone.utc)

    # --- Resolve location: geocoding only (no EXIF for audio) ---
    location = extraction.location.model_copy()
    geo_result = resolve_location(audio_path, extraction.location.address_text)
    geocoding_confidence: float | None = None
    if geo_result is not None:
        location.lat = geo_result.lat
        location.lng = geo_result.lng
        location.district = geo_result.district
        geocoding_confidence = geo_result.confidence
        location.geocoding_confidence = geocoding_confidence
    else:
        # Coarse NGO fallback. Same rationale as form pipeline — matcher
        # always sees numbers, the review flag tells coordinator the
        # coordinate is approximate.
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
        review_reasons.append("unclear_audio_in_transcription")
    if gen_result.used_fallback_model:
        # Primary failed, fallback (Flash-Lite) produced this. Force review:
        # Flash-Lite has demonstrably hallucinated proper nouns on Indic
        # scripts; we can't trust its self-reported confidence across the
        # quality gap.
        needs_review = True
        review_reasons.append(f"used_fallback_model:{gen_result.model_used}")

    return Need(
        id=f"need_{ULID()}",
        created_at=now,
        updated_at=now,
        status=Status.needs_review if needs_review else Status.open,
        source=Source(
            type=SourceType.voice_note,
            original_file_ref=str(audio_path.resolve()),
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


def extract_voice(audio_path: Path) -> Need:
    """End-to-end: audio path → validated Need.

    Model selection (primary + fallback) is configured via environment
    variables; see pipeline.gemini_client for details.
    """
    if not audio_path.exists():
        sys.exit(f"Audio not found: {audio_path}")

    mime = AUDIO_MIME.get(audio_path.suffix.lower())
    if mime is None:
        sys.exit(
            f"Unsupported audio format: {audio_path.suffix}\n"
            f"Supported: {', '.join(sorted(AUDIO_MIME.keys()))}"
        )

    audio_bytes = audio_path.read_bytes()
    size_mb = len(audio_bytes) / (1024 * 1024)
    if size_mb > INLINE_UPLOAD_WARN_MB:
        # Inline upload limit is 20MB. If we hit this in practice, we'd
        # switch to client.files.upload(). Field worker recordings should
        # be chunked client-side; this is a guard against accidental
        # 30-min uploads.
        print(
            f"  ⚠️  audio is {size_mb:.1f}MB, near the {INLINE_UPLOAD_WARN_MB}MB "
            f"inline limit. May fail; chunk longer recordings client-side."
        )

    prompt = load_prompt()

    print(f"extracting {audio_path.name} ({size_mb:.1f} MB, {mime})...")
    raw, gen_result = call_gemini(audio_bytes, mime, prompt)
    print(
        f"  Gemini returned in {gen_result.duration_ms}ms "
        f"(model: {gen_result.model_used}"
        f"{', via fallback' if gen_result.used_fallback_model else ''})"
    )

    try:
        extraction = NeedExtraction.model_validate(raw)
    except ValidationError:
        # Schema enforcement on Google's side should make this unreachable.
        # If it fires, we want the raw response visible to debug.
        print("VALIDATION FAILED. Raw response:", file=sys.stderr)
        print(json.dumps(raw, indent=2, ensure_ascii=False), file=sys.stderr)
        raise

    need = wrap_extraction(extraction, audio_path, gen_result)
    out_path = write_output(need)

    print(f"  wrote {out_path}")
    print(f"  overall confidence: {need.confidence.overall:.2f}")
    print(f"  needs human review: {need.review.needs_human_review}")
    if need.review.review_reasons:
        print(f"  reasons: {', '.join(need.review.review_reasons)}")

    return need


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python -m pipeline.extract_voice <audio_path>")
    extract_voice(Path(sys.argv[1]))
