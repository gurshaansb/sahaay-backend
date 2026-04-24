"""
Fallback NGO coordinates for Needs whose location can't be resolved.

Used when:
    - Form photo has no EXIF GPS, AND
    - Address-text geocoding (Nominatim) failed or returned nothing useful.

Why a coarse fallback instead of writing lat: null?
    Person 2's matcher expects numbers for lat/lng. Writing nulls risks either
    crashing the matcher or silently dropping the Need from results. Falling
    back to the NGO's own coordinates gives the matcher a reasonable prior
    (volunteers near the NGO are, on average, more likely to reach an
    unknown-location Need than volunteers anywhere else), while review_reasons
    and a low geocoding_confidence make the approximation honest.

TODO: Once /ngos/ngo_dev_001 exists in Firestore with lat/lng fields,
replace this module with a Firestore read (probably in firestore_adapter.py,
or read-once-at-startup in extract_form.py). Two-line change.
"""

# Ludhiana city centre (Clock Tower area).
# Placeholder until /ngos/ngo_dev_001 is created with real coords.
# If the NGO operates elsewhere, change these.
NGO_FALLBACK_LAT = 30.9010
NGO_FALLBACK_LNG = 75.8573

# Label written into review_reasons so dashboards can tell "coarse fallback"
# apart from "fully unresolved". Also lets us audit how often the fallback
# is hit — if it's most records, EXIF extraction is probably broken upstream.
NGO_FALLBACK_LABEL = "ngo_dev_001_placeholder_ludhiana"

# Conservative confidence for the fallback. Low enough that it trips the
# review threshold (REVIEW_THRESHOLD=0.6 in extract_form.py), so every
# fallback-located Need lands in the human-review queue. This is correct:
# a coarse coordinate deserves a look before it's matched.
NGO_FALLBACK_CONFIDENCE = 0.2
