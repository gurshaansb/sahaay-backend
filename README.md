# Needs Intelligence Layer — Ingestion Pipeline

The ingestion side of an NGO–volunteer coordination platform. Takes messy field data — handwritten forms, voice notes, situational photos — and turns it into structured, reviewable, matchable records.

Built for the Google Solution Challenge 2026 (Build with AI). This repo is one of four parts; it owns the **AI/ingestion layer**. Sister components handle backend matching (Firebase/Firestore), the three frontend surfaces (field worker, volunteer, NGO coordinator), and pitch/research.

## The problem

NGOs in India largely run on paper, word-of-mouth, and trust. From the field-research interview with an NGO coordinator (Ludhiana, April 2026):

- Field workers fill paper forms in Hindi, Punjabi, or English. Most data never gets digitised — *"jhanjhat hai"* (too much hassle).
- Verifying whether a beneficiary is genuinely in need takes hours per case. Fake beneficiaries are the coordinator's #1 pain point.
- Cases are often reported by parents, neighbours, or relatives — not the beneficiary themselves. The reporter and the beneficiary are different people, and the data needs to reflect that.
- Volunteers are recruited via Instagram videos. There's no matching by skill, language, or proximity.

## What this pipeline does

Three input modalities, one output schema:

| Input | Pipeline | Example |
|---|---|---|
| **Form image** — handwritten survey form, photographed | `extract_form` | A Hindi/Punjabi field-survey sheet |
| **Voice note** — field worker's spoken description | `extract_voice` | *"Basti Jodhewal mein ek family hai..."* |
| **Situational image** — photo of community-level distress | `extract_situational` | Flooded street, broken hand-pump, damaged structure |

Each pipeline produces the same `Need` Pydantic record: location, category, urgency, requested item, language, skill requirements, verification status, and a verbatim original-language transcript. An adapter translates this internal record into the wire format consumed by the backend's matching engine.

## Architecture

```
input (image/audio)
  → Gemini structured output (response_schema=NeedExtraction)
  → wrap into Need (id, timestamps, geo resolution, review flags)
  → write JSON to output/
  → adapter → Firestore wire format → /needs/{id}
```

A few design decisions worth knowing:

- **Single Gemini call per input.** Transcribe-and-extract in one structured-output request, not two sequential calls. Lower latency, fewer failure modes.
- **All extraction goes through `pipeline/gemini_client.py`.** This wraps the SDK's retry mechanism (tuned to 7 attempts, 90s max delay) and adds *model fallback* — if Flash exhausts retries, it falls back to Flash-Lite. Records produced via fallback are auto-flagged for human review (Flash-Lite has demonstrated lower fidelity on Indic-script proper nouns). A `FORCE_FALLBACK=1` env var exists to demo the fallback path without engineering an outage.
- **`verification_status` is a gate, not a score.** Every Need starts as `unverified`. The matching engine filters these out by default. A coordinator promotes them to `verified` (or `disputed`) via the dashboard. This directly addresses the fake-beneficiary problem from the interview.
- **Adapter pattern for backend.** The internal Pydantic schema is strict; the adapter (`pipeline/firestore_adapter.py`) translates to the backend's wire format. Schema churn on either side is contained to one file.
- **Region-locked geocoding.** Forward queries always include the NGO's operating region (`NGO_DEFAULT_REGION`) and are bounded by a viewbox (`NGO_VIEWBOX`) that hard-rejects out-of-region results. Without this, Nominatim silently resolves "Model Town" to Delhi instead of Ludhiana.
- **Reverse-geocode for `district`.** After coords are resolved, the pipeline reverse-geocodes via Nominatim to populate `location.district`. Results are cached locally in `output/geocode_cache.json` keyed by 4-decimal coords (~11m), so repeated dev runs don't hammer the rate limit.
- **Coarse fallback for missing GPS.** Photos without EXIF GPS, or whose `address_text` doesn't geocode even with region context, fall back to the NGO's own coordinates — the matching engine always sees real numbers, not nulls. Such records are flagged for review so a coordinator can correct them. `district` stays null on fallback (no faking it from NGO HQ coords).
- **Canonical skills vocabulary.** `schema/skills_vocab.json` is the shared source of truth for pipeline (post-extraction filter), matcher (volunteer-Need overlap), and frontend (signup dropdown). A Pydantic `field_validator` on `NeedExtraction.skills_required` silently drops out-of-vocab tags, so Gemini-invented strings like `medical-support` can't break matcher overlap.

## Quick start

```bash
# 1. Set up
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. Configure
export GOOGLE_API_KEY=<your-gemini-key>
# Optional: customise model selection (defaults: flash → flash-lite fallback)
# export GEMINI_PRIMARY_MODEL=gemini-2.5-flash
# export GEMINI_FALLBACK_MODEL=gemini-2.5-flash-lite

# 3. Run a pipeline (form image, voice note, or situational photo)
python -m pipeline.extract_form samples/hindi_form_01.jpg
python -m pipeline.extract_voice samples/voice_note_01.m4a
python -m pipeline.extract_situational samples/<situation>.jpg

# 4. Inspect output
ls output/
```

Output is a JSON file matching `schema.need.Need`. To send it onward to Firestore:

```bash
# Dry run (default — prints payload, writes preview, doesn't touch Firestore)
python -m pipeline.firestore_write output/need_<id>.json

# Live write (requires service account)
export GOOGLE_APPLICATION_CREDENTIALS=<path-to-service-account.json>
export FIREBASE_LIVE=1
python -m pipeline.firestore_write output/need_<id>.json
```

## Schema

`schema/need.py` is the single source of truth (currently v1.3). The high-level shape:

```python
Need(
    id, created_at, updated_at, status,
    verification_status,         # unverified | verified | disputed
    awaiting,                    # None | donor | volunteer | government_facility | ...
    source,                      # form_image | voice_note | situational_image | text_report
    location,                    # lat, lng, address_text, ward_or_area, district, geocoding_confidence
    category,                    # primary (medical / disability_aid / food_ration / ...), tags, secondary
    urgency,                     # score 1–10 + rationale
    content,                     # summary, raw_text (verbatim), extracted_fields, original_language
    skills_required,             # tags from SKILL_VOCAB
    time_sensitivity,            # needed_by, recurring
    confidence,                  # overall, extraction, classification, geocoding
    review,                      # needs_human_review, review_reasons[], reviewed_by/at
    provenance,                  # pipeline_version, gemini_model, prompt_version, duration
    assignment,                  # assigned_volunteer_id, assigned_at
)
```

**`extracted_fields`** holds form-style data extracted by the LLM:

- `respondent_name_*` (the form-filler / reporter), `respondent_contact`
- `patient_contact_number` — the beneficiary's phone, when distinct from reporter
- `informant_relationship` — `parent`, `neighbour`, `self`, `field_worker`, etc.
- `requested_item` — finer-grained than category (`"electric wheelchair"`, `"25kg flour"`)
- `financial_inability_flag` — set true on specific signals (loss of income, single-earner-large-household, explicit unaffordability), not generic poverty markers
- `household_size`, `affected_persons`, `primary_concern_original`, `primary_concern_english`

For situational photos most of these fields are `null`, which is correct: a photo doesn't carry personal data.

## Layout

```
schema/
  need.py                      # Pydantic models. Source of truth.
  skills_vocab.json            # Canonical 15-skill list shared with matcher + frontend.
config/ngo_fallback.py         # NGO coords + region + viewbox for region-locked geocoding.
pipeline/
  gemini_client.py             # Shared LLM client: tuned retry + Flash→Flash-Lite fallback + FORCE_FALLBACK demo path.
  geo.py                       # EXIF GPS + Nominatim forward/reverse geocoding (region-locked, cached).
  extract_form.py              # Form-image → Need.
  extract_voice.py             # Voice note → Need.
  extract_situational.py       # Situational photo → Need.
  transcribe_audio.py          # Audio → text only (used for the NGO interview transcripts).
  firestore_adapter.py         # Need → backend wire format.
  firestore_write.py           # Dry-run or live write to /needs/{id}.
  diff_needs.py                # Compare two Need JSONs (handy for prompt-version regressions).
  seed_dev_ngo.py              # One-off setup for the dev NGO doc.
prompts/
  extract_form_v*.md           # Versioned prompts. Current: v8.
  extract_voice_v*.md          # Current: v8.
  extract_situational_v*.md    # Current: v8.
samples/                       # Test inputs (Hindi/Punjabi forms, voice notes, situational photos).
output/                        # Generated Need JSONs + geocode_cache.json. Gitignored.
secrets/                       # Service-account JSONs. Gitignored.
```

## Prompts

Each pipeline reads a versioned prompt from `prompts/`. Versions exist as separate files (`extract_form_v4.md`, `extract_form_v5.md`, etc.), and each Need records the prompt version that produced it under `provenance.prompt_version`. Use `python -m pipeline.diff_needs` to compare runs across prompt versions.

When changing prompt behaviour: bump the version, ship as a new file, update `PROMPT_VERSION` in the corresponding `extract_*.py`. Don't edit old versions in place — the version-stamping in provenance becomes useless if you do.

## Environment variables

Required:

- `GOOGLE_API_KEY` (or `GEMINI_API_KEY`) — for Gemini.

Optional:

- `GEMINI_PRIMARY_MODEL` — default `gemini-2.5-flash`. The first model `gemini_client` tries.
- `GEMINI_FALLBACK_MODEL` — default `gemini-2.5-flash-lite`. Used only when the primary exhausts retries on transient errors (5xx, 408, 429).
- `GEMINI_MODEL` — *legacy* single-model override. If set, disables fallback (uses the single named model with no rescue path). Useful for testing one specific model in isolation.
- `FORCE_FALLBACK=1` — skips primary entirely, calls fallback directly. Used to demo the fallback path without engineering a real outage. Records still get `used_fallback_model=True` so review-flagging behaves identically. Do NOT set in production.
- `GOOGLE_APPLICATION_CREDENTIALS` — path to Firebase service account JSON. Required only for live Firestore writes.
- `FIREBASE_LIVE=1` — explicit opt-in for live Firestore writes. Without this, `firestore_write` runs in dry-run mode.

## Testing the pipeline

There are no unit tests yet (this is hackathon code). The closest equivalent is running the pipelines on the sample inputs in `samples/` and inspecting outputs:

```bash
# Form pipeline — Hindi survey form
python -m pipeline.extract_form samples/hindi_form_01.jpg

# Voice pipeline — fake field-worker voice note (Hindi/English mix)
python -m pipeline.extract_voice samples/voice_note_01.m4a

# Situational pipeline — flood photo
python -m pipeline.extract_situational samples/Monsoon_Floods_and_Climate_Displacement.jpg
```

Use `pipeline.diff_needs` to compare two runs:

```bash
python -m pipeline.diff_needs output/need_<old_id>.json output/need_<new_id>.json
```

Useful when iterating on prompts — you can see exactly which fields a prompt change affected.

## Known limitations

A few things that are deliberate punts, not bugs:

- **Flash-Lite hallucinates Indic-script proper nouns.** Cross-script wordplay or low-quality audio can trigger plausible-but-wrong outputs (e.g., transcribing a place name as a similar-sounding different place). Records produced by Flash-Lite (the fallback model) are force-flagged for human review.
- **Nominatim coverage is patchy for rural India.** Village-level addresses (e.g. "Pind Chak Number 17") often return no result even with region context, since OSM doesn't index ad-hoc village identifiers. Workaround: NGO coarse-fallback fires and the record is flagged for review.
- **Urgency scoring is fuzzy.** The model occasionally scores routine-logistics cases at 7–8. Calibration needs more sample data.
- **Multi-digit Indic numerals occasionally misread.** Multi-digit Devanagari/Gurmukhi numerals (e.g. ੧੨, २१) sometimes get transcribed wrong; single digits are reliable.
- **No automated NGO verification.** NGOs submit registration IDs (12A/80G, Darpan, Society) at signup; a human approves them. Cross-checking against government registries is roadmap, not MVP.

## Status

MVP-complete on the ingestion side as of April 26, 2026. End-to-end validated through the pipeline → Firestore → matcher chain (test Need produced ranked volunteer matches via skill overlap + geographic proximity). All three input pipelines run on real Hindi/Punjabi handwritten forms, voice notes (Hindi/Punjabi/code-switched), and situational photos. Phase 1 deliverable due April 28.
