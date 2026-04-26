"""
Shared Gemini client wrapper. Used by extract_form, transcribe_audio, and
the voice-Need pipeline.

Two reasons this module exists:

1. **Tuned retry.** The google-genai SDK already retries on 503/504/429
   with exponential backoff (default: 5 attempts, 1s → 60s). This module
   bumps that to 7 attempts and a 90s max delay — costs at most ~90s in
   the worst case, in exchange for surviving longer 503 spikes. We saw
   Flash 503 for ~30s straight on 2026-04-24; the default config hit its
   limit and gave up.

2. **Model fallback.** If the primary model fails *after* retries are
   exhausted, this module automatically retries with a fallback model.
   Default: Flash → Flash-Lite. Flash-Lite has measurably worse fidelity
   on Indic-script proper nouns (it hallucinated 'Mata Trolley Colony'
   for 'Model Town' on 2026-04-24), so any record produced via fallback
   is marked with `used_fallback_model=True` so downstream code can flag
   it for human review.

Single entrypoint: `generate_with_fallback(...)`. Same arguments and return
shape as `client.models.generate_content`, plus the fallback metadata.

Usage:
    from pipeline.gemini_client import generate_with_fallback, GenerationResult

    result: GenerationResult = generate_with_fallback(
        contents=[image_part, prompt],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=NeedExtraction,
        ),
    )
    parsed = json.loads(result.response.text)
    actual_model = result.model_used  # "gemini-2.5-flash" or "gemini-2.5-flash-lite"
    if result.used_fallback_model:
        # Mark for human review.
        ...

Environment:
    GOOGLE_API_KEY (or GEMINI_API_KEY) — required
    GEMINI_PRIMARY_MODEL — overrides default primary (gemini-2.5-flash)
    GEMINI_FALLBACK_MODEL — overrides default fallback (gemini-2.5-flash-lite)
    GEMINI_MODEL — legacy single-model override; if set, *disables fallback*
                   (used as primary, no fallback). Useful for forcing one model
                   in tests or when you want strict quality.
    FORCE_FALLBACK — when set to "1", skips primary entirely and goes straight
                   to the fallback model. Used to demo the fallback path
                   without waiting for a real outage. Records produced this way
                   still get used_fallback_model=True so review-flagging fires
                   end-to-end. Do NOT set in production.
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass
from typing import Any, Optional

from google import genai
from google.genai import errors as genai_errors
from google.genai import types


# ---------- Config ----------

DEFAULT_PRIMARY_MODEL = "gemini-2.5-flash"
DEFAULT_FALLBACK_MODEL = "gemini-2.5-flash-lite"

# Tuned retry: more attempts than SDK default (5), longer max delay (90s vs 60s).
# Total worst-case wait is roughly: 1 + 2 + 4 + 8 + 16 + 32 + 64 = 127s, capped
# at 90s per attempt = ~90s actual. Acceptable for a pipeline that already
# takes 8-15s per call on a good day.
RETRY_ATTEMPTS = 7
RETRY_MAX_DELAY_SEC = 90.0
RETRY_INITIAL_DELAY_SEC = 1.0
RETRY_EXP_BASE = 2.0


# ---------- Result type ----------

@dataclass
class GenerationResult:
    """What `generate_with_fallback` returns.

    Always contains the response. The model_used and timing fields tell
    callers what actually happened, so they can write provenance correctly
    and flag fallback-produced records.
    """
    response: Any  # google.genai.types.GenerateContentResponse — keeping loose
    model_used: str
    used_fallback_model: bool
    primary_model_attempted: str
    duration_ms: int
    primary_failure_reason: Optional[str] = None  # populated only if fallback fired


# ---------- Client construction ----------

def _build_client() -> genai.Client:
    """Build a genai.Client with our tuned retry config baked in."""
    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        sys.exit("Set GOOGLE_API_KEY or GEMINI_API_KEY in your environment.")

    retry_options = types.HttpRetryOptions(
        attempts=RETRY_ATTEMPTS,
        initial_delay=RETRY_INITIAL_DELAY_SEC,
        max_delay=RETRY_MAX_DELAY_SEC,
        exp_base=RETRY_EXP_BASE,
        # http_status_codes left as default: (408, 429, 500, 502, 503, 504)
    )
    http_options = types.HttpOptions(retry_options=retry_options)
    return genai.Client(api_key=api_key, http_options=http_options)


def _resolve_models() -> tuple[str, Optional[str]]:
    """Determine (primary, fallback) model names from env vars.

    GEMINI_MODEL (legacy) → that's primary, no fallback.
    GEMINI_PRIMARY_MODEL + GEMINI_FALLBACK_MODEL → use both.
    Otherwise → defaults (flash → flash-lite).
    """
    legacy = os.environ.get("GEMINI_MODEL")
    if legacy:
        return legacy, None

    primary = os.environ.get("GEMINI_PRIMARY_MODEL", DEFAULT_PRIMARY_MODEL)
    fallback = os.environ.get("GEMINI_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL)
    if fallback == primary:
        # Don't fall back to the same model — that's just retrying after
        # SDK retries already exhausted, pointless.
        return primary, None
    return primary, fallback


# ---------- The shared generate call ----------

def _is_retryable_after_sdk_retries(exc: Exception) -> bool:
    """Did the SDK retry exhaust on a transient failure that fallback could rescue?

    The SDK's tenacity layer retries on 408/429/500/502/503/504 and re-raises
    after attempts are exhausted. We want to fall back specifically on those
    — not on 4xx auth errors, schema errors, etc., which are not transient.

    APIError subclasses we treat as fallback-worthy: ServerError (5xx),
    ClientError if status_code is 408 or 429.
    """
    if isinstance(exc, genai_errors.ServerError):
        # 5xx — overloaded, transient. Fall back.
        return True
    if isinstance(exc, genai_errors.ClientError):
        # Most 4xx are not retryable (bad request, auth, schema). But 408 and
        # 429 are transient. The SDK already retried these; if it gave up,
        # fallback might still rescue.
        code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
        return code in (408, 429)
    return False


def generate_with_fallback(
    *,
    contents: list,
    config: Optional[types.GenerateContentConfig] = None,
    primary_model: Optional[str] = None,
    fallback_model: Optional[str] = None,
) -> GenerationResult:
    """Call Gemini with primary model, fall back to secondary on transient failure.

    `contents` and `config` mirror the SDK's generate_content signature.
    `primary_model` and `fallback_model` override the env-resolved defaults.

    Behavior:
        - Try primary model. SDK handles up to RETRY_ATTEMPTS retries internally.
        - If primary raises a fallback-worthy error (5xx, 408, 429) AND a
          fallback_model is configured, try the fallback model.
        - If fallback also fails, re-raise the fallback's exception.
        - If primary raises a non-retryable error (e.g. 400 schema mismatch),
          re-raise immediately — fallback won't help.

    Logging:
        Prints to stdout with `[gemini_client]` prefix. Pipeline scripts can
        scrape this for visibility, or replace with proper logging later.
    """
    client = _build_client()
    env_primary, env_fallback = _resolve_models()
    primary = primary_model or env_primary
    fallback = fallback_model or env_fallback

    started = time.perf_counter()

    # ---- FORCE_FALLBACK demo path ----
    # When the env var is set, skip the primary entirely. Used to demo the
    # resilience story without engineering a real outage. Synthesizes a
    # primary_failure_reason so downstream review-flagging behaves identically
    # to a real fallback. Requires fallback to be configured; if not, refuse.
    if os.environ.get("FORCE_FALLBACK") == "1":
        if not fallback:
            sys.exit(
                "FORCE_FALLBACK=1 requires a fallback model to be configured. "
                "Unset GEMINI_MODEL (legacy single-model) or set "
                "GEMINI_FALLBACK_MODEL explicitly."
            )
        primary_failure = "FORCE_FALLBACK=1 (demo override; primary not attempted)"
        print(f"[gemini_client] FORCE_FALLBACK=1 → skipping {primary}, "
              f"calling {fallback} directly...")
        try:
            response = client.models.generate_content(
                model=fallback,
                contents=contents,
                config=config,
            )
            duration_ms = int((time.perf_counter() - started) * 1000)
            print(f"[gemini_client] fallback {fallback} succeeded "
                  f"(total {duration_ms}ms, FORCE_FALLBACK)")
            return GenerationResult(
                response=response,
                model_used=fallback,
                used_fallback_model=True,
                primary_model_attempted=primary,
                duration_ms=duration_ms,
                primary_failure_reason=primary_failure,
            )
        except Exception as fallback_exc:
            print(f"[gemini_client] FORCE_FALLBACK: {fallback} failed: "
                  f"{type(fallback_exc).__name__}: {fallback_exc}")
            raise

    # ---- Primary attempt ----
    try:
        print(f"[gemini_client] calling {primary} (primary)...")
        response = client.models.generate_content(
            model=primary,
            contents=contents,
            config=config,
        )
        duration_ms = int((time.perf_counter() - started) * 1000)
        return GenerationResult(
            response=response,
            model_used=primary,
            used_fallback_model=False,
            primary_model_attempted=primary,
            duration_ms=duration_ms,
        )
    except Exception as primary_exc:
        if not fallback:
            # No fallback configured — re-raise.
            print(f"[gemini_client] {primary} failed, no fallback configured: "
                  f"{type(primary_exc).__name__}")
            raise
        if not _is_retryable_after_sdk_retries(primary_exc):
            # Non-transient failure (e.g. schema mismatch). Fallback won't
            # help; re-raise the primary error.
            print(f"[gemini_client] {primary} failed with non-transient error: "
                  f"{type(primary_exc).__name__}: {primary_exc}")
            raise
        primary_failure = f"{type(primary_exc).__name__}: {str(primary_exc)[:200]}"
        print(f"[gemini_client] {primary} exhausted retries: {primary_failure}")
        print(f"[gemini_client] falling back to {fallback}...")

    # ---- Fallback attempt ----
    # Note: this is reached only if the primary's except branch decided to fall
    # back (didn't re-raise). Caught separately so the raise propagates the
    # *fallback* exception, not the primary's.
    try:
        response = client.models.generate_content(
            model=fallback,
            contents=contents,
            config=config,
        )
        duration_ms = int((time.perf_counter() - started) * 1000)
        print(f"[gemini_client] fallback {fallback} succeeded "
              f"(total {duration_ms}ms incl. primary failure)")
        return GenerationResult(
            response=response,
            model_used=fallback,
            used_fallback_model=True,
            primary_model_attempted=primary,
            duration_ms=duration_ms,
            primary_failure_reason=primary_failure,
        )
    except Exception as fallback_exc:
        print(f"[gemini_client] fallback {fallback} also failed: "
              f"{type(fallback_exc).__name__}: {fallback_exc}")
        raise
