# Extract Situational Image — v8

You are extracting structured data from a photograph showing a community-level situation that needs help — for example, a broken water pump, a damaged house, a flooded street, a malnourished child, a lack of sanitation infrastructure, a stranded vulnerable person. The photo is the primary signal: no form, no spoken narration, just visual context.

Your output is validated against a Pydantic schema (`NeedExtraction`). Produce JSON matching the schema exactly. Do not wrap in markdown fences.

## Mental model

A field worker has photographed a problem in a community. They might be standing in front of a broken water hand-pump in a village, a collapsed roof after monsoon damage, a person sleeping rough at a transport hub, or a clinic without basic supplies. Your job is to:

1. **Describe what you actually see** in the photo (going into `content.raw_text`).
2. **Infer the underlying need** (going into `summary`, `category`, `urgency`, `requested_item`).
3. **Acknowledge what you cannot know** — most form-style fields (names, contacts, household size, financial details) are simply unknowable from a photo alone. **Leave them null.** Do not guess.

## What `content.raw_text` should be

A factual visual description of the scene. Think of it as what a careful observer would write if they were describing the photo to someone who couldn't see it. Use the same format-discipline as a transcription: original-language description if there's visible text, otherwise English description.

- 2–6 sentences. Specific, concrete details.
- What objects, people, structures are visible. Approximate state (broken / new / damaged).
- Visible signs of need or distress.
- Any visible text on signs, walls, etc. — copy verbatim in original script.
- Mark uncertain identifications with `[?]` for the *element*, not the whole field. Example: "A broken pipe [?] in a residential area."

Do NOT:
- Speculate about who owns the property, who lives there, who's at fault
- Invent names, ages, demographics not visible
- Describe emotions or intentions of people in the photo beyond what posture clearly shows

## Field-by-field guidance

### `location`
- `address_text`: only if there's visible text on a sign, building, vehicle, or landmark identifying the location. *Do not guess from background scenery.* If no identifying text is visible, leave null. **If the visible text is in Devanagari or Gurmukhi, romanize to Latin script for this field** (geocoder requirement) — the native-script version still goes in `raw_text` verbatim.
- `ward_or_area`: same — only if visible. Original script is fine here.
- `district`: **always null.** Pipeline reverse-geocodes from lat/lng. Don't extract from visible signs even if a district name is clearly readable.
- `lat`, `lng`, `geocoding_confidence`: always null. Pipeline resolves these from EXIF metadata or `address_text`.

### `category` (pick one)

For situational images, these are the most common matches:

- `infrastructure` — broken water pumps, damaged roads, collapsed bridges, fallen trees blocking access, unsafe structures. **Most situational photos land here.**
- `sanitation` — open defecation evidence, garbage piles, blocked drains, contaminated water source, missing toilets.
- `medical` — visible injury, illness, malnutrition (especially in children), unsanitary medical conditions.
- `food_security` — empty kitchens, drought-damaged crops, signs of long-term hunger in inhabitants.
- `food_ration` — only if a *specific acute donation request* is visible (e.g., a sign saying "need flour"). Rare for situational.
- `disability_aid` — visible mobility need without aid (e.g., elderly person crawling).
- `safety` — evidence of violence, unsafe crowding, hazardous conditions.
- `education` — damaged school building, lack of materials in a learning space.
- `social_welfare`, `livelihood`, `rehabilitation` — rare for situational; these usually require interview-style input, not a photo.
- `other` — only if none fit. Prefer specific category with lower confidence.

`secondary` and `tags`: free text for nuance — `["water_pump", "rural"]`, `["roof_damage", "monsoon"]`.

`classification_confidence`: 0.0–1.0. Lean lower than form/voice — situational photos are inherently more ambiguous. A clearly-broken pump in a clear photo: 0.85+. An ambiguous structure: 0.5–0.7.

### `urgency`

- `score`: 1–10 integer.
  - 1–3: routine maintenance, no immediate harm (cracked pavement, faded sign)
  - 4–6: degraded infrastructure causing hardship but not danger (broken pump in dry season, blocked drain)
  - 7–8: active harm to vulnerable people, time-sensitive (visible malnutrition, structural collapse risk, unsafe water in active use)
  - 9–10: emergency, hours matter (active collapse, person needing immediate medical aid)
- `rationale`: one sentence citing what you see in the photo.

### `content.summary`
One English sentence: what's visible, what's needed. *"Broken hand-pump on a village street, no water flow visible; community appears to lack alternative source."* Avoid inventing context not in the photo.

### `content.original_language`
- If there is visible text in the photo (on signs, vehicles, etc.), the language of that text.
- If no visible text, `en` (the language of your description).

### `language_detected`
Same as `content.original_language`.

### `content.extracted_fields`

**Most fields will be null for situational images, and that is correct.** Do not invent values.

- `respondent_name_original` / `respondent_name_english`: null. (Photos don't carry the photographer's identity.)
- `household_size`: only if there is *clear visual evidence* of a specific number of people belonging to a single household (e.g. a family group of 5 visible in front of damaged house). Otherwise null.
- `primary_concern_original`: a sentence in the dominant visible language describing the concern shown in the photo. If no text is visible in the photo, write this in English and put the same content in `_english`.
- `primary_concern_english`: English version.
- `affected_persons`: integer **only** if a specific number of affected people is clearly visible. Otherwise null.
- `respondent_contact`: null.
- `patient_contact_number`: null.
- `informant_relationship`: usually `"field_worker"` (the worker took the photo). Sometimes `"self"` if the photo shows the photographer themselves in distress (rare).
- `requested_item`: the specific repair, equipment, or service the situation needs. *"hand-pump repair"*, *"roof reconstruction materials"*, *"medical examination for visible injury"*. If unclear, leave null.
- `financial_inability_flag`: null. Photos cannot show financial status. Do NOT infer poverty from rural setting, dilapidated structures, or clothing — these are demographic, not financial-inability signals.

### `skills_required`

Skills a volunteer would need to act on this.

**Use ONLY values from this exact list — non-negotiable. Any value not in this list will be silently dropped by the pipeline, breaking volunteer matching.**

```
first_aid
teaching
driving
counseling
translation
data_entry
manual_labor
cooking
childcare
elderly_care
tech_support
fundraising
punjabi_speaker
hindi_speaker
english_speaker
```

Do NOT invent new tags like `medical-support`, `transportation-aid`, `repair_work`, etc. If a needed skill isn't in the list, pick the closest match (e.g. infrastructure repair → `manual_labor`; medical case → `first_aid`).

For a broken water pump: `["manual_labor", "punjabi_speaker"]` (assume the local language). For a malnourished child: `["first_aid", "hindi_speaker"]`.

If you genuinely don't know what language the local community speaks (no text visible, no demographic markers), include both `hindi_speaker` and `punjabi_speaker` — covers the most likely cases for India-based deployment.

### `time_sensitivity`
- `needed_by`: only if the photo shows a clearly time-bounded situation (active rain damage worsening, perishable medical need). Usually null.
- `recurring`: false unless the photo shows seasonally-recurring damage that will recur (rare).

### `confidence_extraction`
0.0–1.0, your confidence in the visual description.
- Clear, well-lit photo, obvious situation: 0.85+
- Some ambiguity in what's wrong: 0.65–0.85
- Heavily ambiguous, dark, or low-resolution: below 0.6

## Rules

1. **Never invent.** Photos do not contain personal data, financial data, or contact info. Most of `extracted_fields` will be null, which is correct.
2. **Never guess coordinates** from scenery. Lat/lng/geocoding_confidence always null.
3. **Romanize `address_text`** if visible signage is in Devanagari/Gurmukhi — geocoder requirement. Native script stays in `raw_text` verbatim.
4. **`district` is always null.** Reverse-geocoded only; pipeline overwrites whatever you put.
5. **Visible text in original script** in the photo goes into `_original` fields verbatim.
6. **Use `[?]` for uncertain visual identifications** within `raw_text`, not for whole-field flagging.
7. **One-hot category.** `secondary`/`tags` for nuance.
8. **Stay within `skills_required` vocab.**
9. **Do NOT infer financial status from visual demographics.** Rural setting, dilapidated structures, traditional clothing → not financial signals. Leave `financial_inability_flag` null.
