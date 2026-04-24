"""
Audio transcription via Gemini.

Why this file exists:
    Two use cases, same underlying capability:
      (a) Tonight: transcribe a 15-min NGO coordinator interview so
          Gurshaan can take notes from text rather than ear.
      (b) Later: foundation of the voice-input pipeline (field worker
          records "family in Basti Jodhewal needs X" — we turn that into
          a structured Need).

    This module does (a). Shares 80% of its code with what (b) will need.
    When we build the voice pipeline, we'll add a `transcribe_and_structure`
    function alongside this one.

Supported formats (per Gemini docs): mp3, wav, aiff, aac, ogg, flac, m4a.
WhatsApp audio is usually .opus or .m4a — both work.

Usage:
    export GOOGLE_API_KEY=...
    python -m pipeline.transcribe_audio samples/ngo_interview_01.m4a
    python -m pipeline.transcribe_audio samples/ngo_interview_01.m4a --translate

Writes:
    output/<audio_filename>.transcript.txt       — original language
    output/<audio_filename>.transcript.en.txt    — English (if --translate)
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from google import genai
from google.genai import types


# Model choice:
#   gemini-2.5-flash handles audio well and is on the free tier.
#   gemini-2.5-pro would be marginally better but quota is 0 on your account.
#   Fall back to flash-lite via env override if flash is 503-ing.
DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

OUTPUT_DIR = Path(__file__).parent.parent / "output"

# MIME types Gemini accepts for audio. We map by suffix.
AUDIO_MIME = {
    ".mp3": "audio/mp3",
    ".wav": "audio/wav",
    ".aiff": "audio/aiff",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".opus": "audio/ogg",  # WhatsApp voice notes — send as ogg; Gemini handles it.
}


TRANSCRIPTION_PROMPT = """You are a transcription engine. Transcribe the attached audio exactly as spoken.

Rules:
- Preserve the original language(s). Do not translate.
- If speakers switch languages mid-sentence (Hindi ↔ English ↔ Punjabi), preserve the switching exactly as it occurred.
- Use the native script for each language: Devanagari for Hindi, Gurmukhi for Punjabi, Latin for English.
- Add speaker labels when distinguishable: "Speaker 1:", "Speaker 2:". If you can identify roles from context (interviewer / NGO worker / coordinator), use those labels instead.
- Add approximate timestamps every 30–60 seconds in the format [MM:SS].
- Mark unclear audio with [inaudible] rather than guessing.
- Do not add summaries, headings, or commentary. Just the transcript.
- No markdown fences. No preamble. No postamble.
"""


TRANSLATION_PROMPT = """You are a translation engine. The attached audio contains a conversation, possibly in Hindi, Punjabi, or English (or a mix).

Task: produce an English translation of everything said, preserving:
- Speaker turns with labels ("Speaker 1:", "Speaker 2:", or contextual roles).
- Timestamps every 30–60 seconds in [MM:SS] format.
- The meaning and register — if someone is being formal, translate formally; if casual, casually.
- Domain-specific terms in their native form with English gloss in parentheses on first occurrence. Example: "zaroorat-mand (needy) families".
- Mark unclear audio with [inaudible].

No summary. No commentary. Just the translated transcript.
"""


def _resolve_mime(audio_path: Path) -> str:
    mime = AUDIO_MIME.get(audio_path.suffix.lower())
    if mime is None:
        sys.exit(
            f"Unsupported audio format: {audio_path.suffix}\n"
            f"Supported: {', '.join(sorted(AUDIO_MIME.keys()))}"
        )
    return mime


def transcribe(
    audio_path: Path,
    translate: bool = False,
    model: str = DEFAULT_MODEL,
) -> str:
    """Send audio to Gemini, return text.

    For 5–15 minute audio files, Gemini uses the File API under the hood —
    the SDK handles upload transparently via types.Part.from_bytes for files
    under ~20MB. Larger files would need client.files.upload explicitly, but
    a 15-min m4a is usually 3–8MB, well under the threshold.
    """
    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        sys.exit("Set GOOGLE_API_KEY in your environment.")

    if not audio_path.exists():
        sys.exit(f"Audio not found: {audio_path}")

    mime = _resolve_mime(audio_path)
    audio_bytes = audio_path.read_bytes()
    size_mb = len(audio_bytes) / (1024 * 1024)
    print(f"[{model}] {'translating' if translate else 'transcribing'} "
          f"{audio_path.name} ({size_mb:.1f} MB, {mime})...")

    if size_mb > 18:
        # Inline upload limit is 20MB; leave buffer. If you hit this, we'd
        # switch to client.files.upload() which supports up to 2GB.
        print(f"  ⚠️  File is {size_mb:.1f}MB, close to inline limit. "
              f"If this fails, we'll need to switch to the File API.")

    client = genai.Client(api_key=api_key)
    prompt = TRANSLATION_PROMPT if translate else TRANSCRIPTION_PROMPT

    started = time.perf_counter()
    response = client.models.generate_content(
        model=model,
        contents=[
            types.Part.from_bytes(data=audio_bytes, mime_type=mime),
            prompt,
        ],
    )
    duration_s = time.perf_counter() - started
    print(f"  Gemini returned in {duration_s:.1f}s")

    return response.text


def _output_path(audio_path: Path, translated: bool) -> Path:
    OUTPUT_DIR.mkdir(exist_ok=True)
    stem = audio_path.stem
    suffix = ".transcript.en.txt" if translated else ".transcript.txt"
    return OUTPUT_DIR / f"{stem}{suffix}"


def main() -> None:
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        sys.exit(
            "Usage: python -m pipeline.transcribe_audio <audio_path> [--translate]\n"
            "\n"
            "Without --translate: preserves original language (Hindi in native script, etc.)\n"
            "With --translate: produces English translation."
        )

    audio_path = Path(args[0])
    translate = "--translate" in args[1:]

    # Run original-language transcription first (always useful).
    text = transcribe(audio_path, translate=False)
    out = _output_path(audio_path, translated=False)
    out.write_text(text, encoding="utf-8")
    print(f"  wrote {out}")

    # If --translate, run a second call for English.
    if translate:
        text_en = transcribe(audio_path, translate=True)
        out_en = _output_path(audio_path, translated=True)
        out_en.write_text(text_en, encoding="utf-8")
        print(f"  wrote {out_en}")


if __name__ == "__main__":
    main()
