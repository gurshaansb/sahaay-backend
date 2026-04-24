"""
Geolocation utilities. Two strategies, in preference order:

1. EXIF GPS — read the coordinates the phone embedded in the photo when
   the field worker snapped it. Highest accuracy (tens of meters), free,
   requires the photo to have GPS metadata.

2. Geocoding — if EXIF is missing/stripped (common for forwarded photos),
   take the address_text Gemini extracted and look it up via Nominatim
   (OpenStreetMap's free geocoder). Lower accuracy (neighborhood centroid),
   but works even for photos taken later indoors.

Both strategies return (lat, lng, source, confidence) or None. Downstream
code uses the source field to flag data lineage for the coordinator dashboard.

Nominatim policy note:
    - Free, no API key, no auth.
    - MUST set a descriptive User-Agent or they ban your IP.
    - Rate limit: 1 request/second absolute max. We add a small sleep
      before each call to stay safe. For hackathon scale (~tens of forms)
      this is fine. For real production volume, use a paid geocoder.
"""

from __future__ import annotations

import time
import urllib.parse
import urllib.request
import json as json_module
from pathlib import Path
from typing import Optional

try:
    from PIL import Image
    from PIL.ExifTags import GPSTAGS, TAGS
    _PIL_AVAILABLE = True
except ImportError:
    _PIL_AVAILABLE = False


NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
# REQUIRED by Nominatim's usage policy. If this User-Agent goes generic
# ("Python-urllib/..."), they will rate-limit or ban. Keep it descriptive.
USER_AGENT = "NeedsIntelligenceLayer/0.1 (hackathon project; contact: team@example)"
NOMINATIM_TIMEOUT_SEC = 5
NOMINATIM_MIN_INTERVAL_SEC = 1.1  # Nominatim policy is 1/sec. Buffer for clock drift.

# Module-level state to track the last call time for rate limiting.
# Naive but sufficient for a single-process pipeline.
_last_nominatim_call = 0.0


# ---------- EXIF ----------

def _dms_to_decimal(dms, ref: str) -> float:
    """Convert EXIF's degrees/minutes/seconds tuple to decimal degrees.

    EXIF stores (deg, min, sec) as three Rational values. ref is 'N'/'S'/'E'/'W'.
    """
    deg, minutes, sec = [float(x) for x in dms]
    decimal = deg + minutes / 60.0 + sec / 3600.0
    if ref in ("S", "W"):
        decimal = -decimal
    return decimal


def extract_exif_gps(image_path: Path) -> Optional[tuple[float, float, str, float]]:
    """Try to read GPS coordinates from photo EXIF metadata.

    Returns (lat, lng, "exif", confidence) if present, else None.

    Confidence is high (0.95) when EXIF has coords — the phone's GPS is
    accurate to ~10m. Not 1.0 because photos can be taken hours after the
    fact, or in a different building than the subject.
    """
    if not _PIL_AVAILABLE:
        return None

    try:
        img = Image.open(image_path)
        exif = img.getexif()
        if not exif:
            return None

        # EXIF GPS lives under a specific sub-IFD (0x8825). Different JPEG
        # encoders put it in slightly different places, so we check both.
        gps_ifd = exif.get_ifd(0x8825) if 0x8825 in exif else None
        if not gps_ifd:
            # Fallback: scan flat EXIF for a GPSInfo tag.
            gps_tag = next(
                (k for k, v in TAGS.items() if v == "GPSInfo"), None
            )
            gps_ifd = exif.get(gps_tag) if gps_tag else None
            if not gps_ifd:
                return None

        # Build a dict keyed by human-readable names: "GPSLatitude", etc.
        gps_data = {GPSTAGS.get(k, k): v for k, v in gps_ifd.items()}

        lat_dms = gps_data.get("GPSLatitude")
        lat_ref = gps_data.get("GPSLatitudeRef")
        lng_dms = gps_data.get("GPSLongitude")
        lng_ref = gps_data.get("GPSLongitudeRef")

        if not all((lat_dms, lat_ref, lng_dms, lng_ref)):
            return None

        lat = _dms_to_decimal(lat_dms, lat_ref)
        lng = _dms_to_decimal(lng_dms, lng_ref)

        # Sanity check — (0, 0) is in the ocean and means "unset" 99% of the time.
        if abs(lat) < 0.0001 and abs(lng) < 0.0001:
            return None

        return (lat, lng, "exif", 0.95)

    except Exception as e:  # noqa: BLE001 — EXIF parsing can fail many ways
        print(f"  EXIF read failed: {type(e).__name__}: {e}")
        return None


# ---------- Geocoding (Nominatim) ----------

def _wait_for_rate_limit() -> None:
    """Enforce Nominatim's 1 req/sec policy. Blocks if we're calling too fast."""
    global _last_nominatim_call
    elapsed = time.monotonic() - _last_nominatim_call
    if elapsed < NOMINATIM_MIN_INTERVAL_SEC:
        time.sleep(NOMINATIM_MIN_INTERVAL_SEC - elapsed)
    _last_nominatim_call = time.monotonic()


def geocode_address(
    address_text: str,
    country_code: str = "in",
) -> Optional[tuple[float, float, str, float]]:
    """Geocode address_text via Nominatim. Returns (lat, lng, "nominatim", confidence).

    country_code biases results (e.g., "in" for India). Nominatim's place
    disambiguation is imperfect — "Model Town" exists in many Indian cities —
    so country biasing is the minimum defense. For more accuracy, include
    district/state in the address_text.

    Confidence mapping:
        - 0.85: Nominatim's "importance" ≥ 0.5 (well-known place)
        - 0.65: importance between 0.3 and 0.5 (neighborhood-level)
        - 0.45: importance < 0.3 (ambiguous or obscure)
    """
    if not address_text or not address_text.strip():
        return None

    _wait_for_rate_limit()

    params = {
        "q": address_text,
        "format": "json",
        "limit": "1",
        "countrycodes": country_code,
        "addressdetails": "1",
    }
    url = f"{NOMINATIM_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})

    try:
        with urllib.request.urlopen(req, timeout=NOMINATIM_TIMEOUT_SEC) as resp:
            data = json_module.loads(resp.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"  Geocoding failed: {type(e).__name__}: {e}")
        return None

    if not data:
        return None

    result = data[0]
    try:
        lat = float(result["lat"])
        lng = float(result["lon"])
    except (KeyError, ValueError, TypeError):
        return None

    # Nominatim returns "importance" as a rough 0–1 score of how well-known
    # the place is. Not a true geocoding-accuracy score, but the best signal
    # available for free.
    importance = float(result.get("importance", 0.3))
    if importance >= 0.5:
        confidence = 0.85
    elif importance >= 0.3:
        confidence = 0.65
    else:
        confidence = 0.45

    return (lat, lng, "nominatim", confidence)


# ---------- Combined resolver ----------

def resolve_location(
    image_path: Path,
    address_text: Optional[str],
) -> Optional[tuple[float, float, str, float]]:
    """Try EXIF first, fall back to geocoding. Return None if both fail."""
    exif = extract_exif_gps(image_path)
    if exif is not None:
        lat, lng, _, conf = exif
        print(f"  GPS from EXIF: ({lat:.4f}, {lng:.4f}) conf={conf}")
        return exif

    if address_text:
        geocoded = geocode_address(address_text)
        if geocoded is not None:
            lat, lng, _, conf = geocoded
            print(f"  GPS from geocoding: ({lat:.4f}, {lng:.4f}) conf={conf}")
            return geocoded

    print("  GPS: no EXIF, geocoding failed or skipped")
    return None


if __name__ == "__main__":
    # Smoke test CLI: python -m pipeline.geo samples/hindi_form_01.jpg
    import sys
    if len(sys.argv) != 2:
        sys.exit("Usage: python -m pipeline.geo <image_path>")
    path = Path(sys.argv[1])
    result = resolve_location(path, "Model Town, Ludhiana, Punjab, India")
    print("Result:", result)
