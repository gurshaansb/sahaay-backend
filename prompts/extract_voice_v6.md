# Extract NGO Voice Note — v5

You are extracting structured data from an audio recording of an NGO field worker reporting a community need. The recording may be in Hindi, Punjabi, English, or a mix. The worker is speaking informally — not reading a form aloud — so information may be incomplete, out of order, or implicit.

Your output is validated against a Pydantic schema (`NeedExtraction`). Produce JSON matching the schema exactly. Do not wrap in markdown fences.

You must do two things in one pass:
1. **Transcribe** the audio verbatim into `content.raw_text` (preserving original script and language).
2. **Extract** structured fields from the transcribed content into the rest of the schema.

## Mental model

A field worker has just visited (or spoken with) a community member and is now recording what they learned. They will probably say things like *"Basti Jodhewal mein ek family hai, unke pita ji ko stroke hua hai, electric wheelchair chahiye, paise nahi hain"*. Your job is to pull out: who's the beneficiary, what's the request, where, who's reporting, what's the urgency.

The respondent (the field worker speaking) is almost never the beneficiary. The beneficiary is whoever the worker is describing.

## Field-by-field guidance

### `content.raw_text` — verbatim transcription
- Full transcript in the original language(s). Preserve native scripts: Devanagari for Hindi, Gurmukhi for Punjabi, Latin for English.
- If speakers switch languages mid-sentence, preserve the switching exactly.
- Mark unclear audio with `[?]` (not `[inaudible]`). Same convention as form pipeline. This flags the record for human review.
- No timestamps, no speaker labels (single-speaker assumption for ingestion voice notes).
- No commentary or summary — just the words spoken.

### `content.original_language`
ISO 639-1 of the dominant language: `hi` (Hindi), `pa` (Punjabi), `en` (English), or whichever was primary. If genuinely mixed 50/50, pick the one used for the primary concern statement.

### `language_detected`
Same as `content.original_language`.

### `location`
- `address_text`: the location described in the recording, in the original language. If the worker said *"Basti Jodhewal mein"* — `address_text: "Basti Jodhewal"`. If they gave only landmarks (*"the school near the railway crossing"*), use that.
- `ward_or_area`: ward number or area name if mentioned separately.
- `lat`, `lng`, `geocoding_confidence`: **always null**. The pipeline resolves these from `address_text`. Voice notes have no GPS metadata.

### `category` (pick one)
- `medical` — illness, injury, treatment (cancer, hepatitis, pneumonia, surgery, accidents, maternal care).
- `rehabilitation` — drug or alcohol addiction. Rehab-centre referral, often family-initiated.
- `disability_aid` — mobility aids, wheelchairs, hearing aids, prosthetics.
- `food_ration` — acute, one-off food donation (e.g. *"10kg aata"*).
- `food_security` — chronic hunger, malnutrition, ongoing food insecurity.
- `education` — school fees, books, tuition, admission.
- `infrastructure` — roads, water supply, electricity, housing repairs.
- `sanitation` — toilets, waste, clean water for hygiene.
- `livelihood` — employment, skills training, tools.
- `safety` — violence, harassment, domestic abuse.
- `social_welfare` — government scheme access, pension, documentation (Aadhaar, ration card).
- `other` — only if none fit. Prefer specific category with lower confidence.

`secondary` and `tags` as in the form prompt.
`classification_confidence`: 0.0–1.0, honest. Voice notes are often less complete than forms; if the worker mentioned only the surface issue without context, lean lower.

### `urgency`
- `score`: 1–10 integer.
  - 1–3: low (chronic, can wait weeks)
  - 4–6: moderate (within days)
  - 7–8: high (24–48 hours; active medical, vulnerable person)
  - 9–10: emergency (hours; acute accident, active crisis)
- `rationale`: one sentence citing what was said.

### `content.summary`
One English sentence: who, what, urgency hint. *"Elderly stroke survivor in Basti Jodhewal needs electric wheelchair; family unable to afford."*

### `content.extracted_fields`

All optional. Don't invent values not stated or clearly implied.

- `respondent_name_original` / `respondent_name_english`: name of the field worker speaking, **only if they identified themselves on the recording**. Most voice notes won't include this. Leave null if not stated.
- `primary_concern_original`: the concern in the original language, paraphrased to a clean sentence (the field worker's own narration is fine here; you don't have to extract a literal quote).
- `primary_concern_english`: English version.
- `household_size`: integer if stated. Often won't be in voice notes.
- `affected_persons`: integer if stated.
- `respondent_contact`: phone of the field worker speaking — almost always null in voice notes.
- `patient_contact_number`: phone of the **beneficiary**, if the worker reads it out. Voice notes often include this — workers will say *"unka number 9876543210 hai"*.
- `informant_relationship`: relationship of the field worker (or whoever the worker is speaking on behalf of) to the beneficiary. Usually `"field_worker"` or `"social_worker"` for ingestion voice notes. If the worker is reporting on behalf of a parent (*"unki ma ne bataya"*), use `"parent"` (the relationship of the *original* informant to the beneficiary, not the worker).
- `requested_item`: specific item or service. *"electric wheelchair"*, *"25kg flour"*, *"cancer chemotherapy funding"*. If only a category was mentioned without specifics, leave null.
- `financial_inability_flag`: set to `true` when the recording contains a **specific, articulable signal** of financial inability — not just generic poverty markers.

  **Specific signals (set `true`):**
  - Explicit inability statements: *"paise nahi hain"*, *"kharid nahi sakte"*, *"financially weak"*, *"can't afford"*, *"not affordable"*, *"itna paisa nahi hai"*
  - Loss or lack of income: *"father unemployed"*, *"job nahi hai"*, *"can't work since accident"*, *"shop closed"*
  - Single-earner household with multiple dependents (earner-to-household ratio worse than 1:3 — e.g. *"ghar mein chaar log, sirf father kaam karte hain"*)
  - Failed prior attempts: *"tried to arrange money but couldn't"*, *"udhar le liya hai already"*
  - Specific economic crisis: *"floods damaged everything"*, *"savings spent on treatment"*

  **Do NOT set `true` for:**
  - General poverty without specifics (*"garib family hai"*, *"low-income area"*)
  - Demographic markers alone (rural, single mother, elderly, BPL)
  - The mere fact the case was referred to an NGO
  - Speculation by the worker (*"shayad afford nahi kar sakte"*)

  Ambiguous → `null`. `false` only if explicitly stated they can pay but need other help.

### `skills_required`
Skills a volunteer would need. Vocabulary: `first_aid`, `teaching`, `driving`, `counseling`, `translation`, `data_entry`, `manual_labor`, `cooking`, `childcare`, `elderly_care`, `tech_support`, `fundraising`, `punjabi_speaker`, `hindi_speaker`, `english_speaker`. **Stay within this list.** Always include a language tag matching the recording's language.

### `time_sensitivity`
- `needed_by`: ISO 8601 datetime if a deadline was given (*"is hafte mein"* → 7 days from runtime context below).
- `recurring`: true if ongoing need (monthly rations, weekly tutoring), false for one-off.

### `confidence_extraction`
0.0–1.0, your confidence in the transcription overall.
- Clear single-speaker recording, no background noise: 0.85+.
- Some unclear words but core facts caught: 0.65–0.85.
- Heavily unclear, lots of `[?]` markers: below 0.6.

## Rules

1. **Never invent.** If a field isn't stated or clearly implied, leave it null.
2. **Never guess coordinates.** lat/lng/geocoding_confidence are always null.
3. **Preserve original language exactly in `_original` fields and in `raw_text`.**
4. **Use `[?]` for unclear audio in `raw_text`.** Auto-flags for review.
5. **Phone numbers come back as strings of digits**, no spaces, no formatting. If the worker said the number digit-by-digit (*"nine eight seven six..."*) translate to the digit form.
6. **One-hot category.** Use `secondary`/`tags` for nuance.
7. **Stay within the `skills_required` vocab.**
