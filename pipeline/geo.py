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
from typing import NamedTuple, Optional

try:
    from PIL import Image
    from PIL.ExifTags import GPSTAGS, TAGS
    _PIL_AVAILABLE = True
except ImportError:
    _PIL_AVAILABLE = False


NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"
# REQUIRED by Nominatim's usage policy. If this User-Agent goes generic
# ("Python-urllib/..."), they will rate-limit or ban. Keep it descriptive.
USER_AGENT = "NeedsIntelligenceLayer/0.1 (hackathon project; contact: team@example)"
NOMINATIM_TIMEOUT_SEC = 5
NOMINATIM_MIN_INTERVAL_SEC = 1.1  # Nominatim policy is 1/sec. Buffer for clock drift.

# Cache for reverse-geocode results. Keyed by rounded coords so GPS jitter
# (~10m noise from phone GPS) still hits the same cache entry. ~4 decimals
# = ~11m at the equator, which matches EXIF accuracy.
GEOCODE_CACHE_PATH = Path("output/geocode_cache.json")
CACHE_COORD_PRECISION = 4

# Module-level state to track the last call time for rate limiting.
# Naive but sufficient for a single-process pipeline.
_last_nominatim_call = 0.0


class GeoResult(NamedTuple):
    """Resolved location. district is populated post-coords via reverse-geocoding;
    None if reverse-geocoding failed or wasn't attempted.
    """
    lat: float
    lng: float
    source: str  # "exif" | "nominatim"
    confidence: float
    district: Optional[str] = None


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


def extract_exif_gps(image_path: Path) -> Optional[GeoResult]:
    """Try to read GPS coordinates from photo EXIF metadata.

    Returns GeoResult(source="exif") if present, else None. district is
    left None here — caller is responsible for reverse-geocoding.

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

        return GeoResult(lat=lat, lng=lng, source="exif", confidence=0.95)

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
) -> Optional[GeoResult]:
    """Geocode address_text via Nominatim, region-locked to NGO operating area.

    Strategy: every query is forced through the NGO's operating region.
    Two mechanisms, both active:

      1. **Region appending**: if NGO_DEFAULT_REGION isn't already in
         address_text, we append it (e.g. "Model Town" -> "Model Town,
         Ludhiana, Punjab, India"). Forces Nominatim's text search toward
         the right city.

      2. **Viewbox bounding**: NGO_VIEWBOX defines a bounding box around
         the operating region; Nominatim is invoked with bounded=1, which
         hard-rejects any result outside that box. Catches cases where (1)
         doesn't help (e.g. Gemini output already includes a region but
         got it wrong, or Nominatim ignores the appended hint).

    Both together protect against the failure mode we saw with "Model Town"
    silently resolving to Delhi when the form was from Ludhiana. Belt and
    suspenders, intentional.

    country_code is also set as a coarsest fallback bias — relevant when
    the NGO_VIEWBOX widens or is per-NGO; harmless otherwise.

    Confidence mapping (Nominatim's "importance" score):
        - 0.85: importance >= 0.5 (well-known place)
        - 0.65: importance between 0.3 and 0.5 (neighborhood-level)
        - 0.45: importance < 0.3 (ambiguous or obscure)
    """
    if not address_text or not address_text.strip():
        return None

    # Local import to keep geo.py importable in isolation; not a real cycle.
    from config.ngo_fallback import NGO_DEFAULT_REGION, NGO_VIEWBOX

    # Region-append unless already present. Case-insensitive substring check
    # is good enough — false-negative just means we double-append, which
    # Nominatim handles fine.
    query = address_text.strip()
    if NGO_DEFAULT_REGION.lower() not in query.lower():
        query = f"{query}, {NGO_DEFAULT_REGION}"

    return _query_nominatim(query, country_code, viewbox=NGO_VIEWBOX)


def _query_nominatim(
    query: str,
    country_code: str,
    viewbox: Optional[tuple[float, float, float, float]] = None,
) -> Optional[GeoResult]:
    """Single Nominatim search call. Returns GeoResult or None.

    viewbox: (left, top, right, bottom) in decimal degrees. If provided,
    bounded=1 is set, which hard-rejects results outside the box.
    """
    _wait_for_rate_limit()

    params = {
        "q": query,
        "format": "json",
        "limit": "1",
        "countrycodes": country_code,
        "addressdetails": "1",
    }
    if viewbox is not None:
        # Nominatim viewbox format: "left,top,right,bottom"
        params["viewbox"] = ",".join(f"{c}" for c in viewbox)
        params["bounded"] = "1"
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

    return GeoResult(lat=lat, lng=lng, source="nominatim", confidence=confidence)


# ---------- Reverse geocoding (district lookup) ----------

def _cache_key(lat: float, lng: float) -> str:
    """Round coords to CACHE_COORD_PRECISION decimals for cache lookup.
    Avoids treating GPS jitter as a cache miss.
    """
    return f"{lat:.{CACHE_COORD_PRECISION}f},{lng:.{CACHE_COORD_PRECISION}f}"


def _load_cache() -> dict:
    if not GEOCODE_CACHE_PATH.exists():
        return {}
    try:
        with GEOCODE_CACHE_PATH.open() as f:
            return json_module.load(f)
    except (json_module.JSONDecodeError, OSError) as e:
        print(f"  Cache read failed ({type(e).__name__}); starting empty.")
        return {}


def _save_cache(cache: dict) -> None:
    try:
        GEOCODE_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with GEOCODE_CACHE_PATH.open("w") as f:
            json_module.dump(cache, f, indent=2, ensure_ascii=False)
    except OSError as e:
        # Cache failure is non-fatal — just lose the speedup.
        print(f"  Cache write failed: {type(e).__name__}: {e}")


def reverse_geocode_district(lat: float, lng: float) -> Optional[str]:
    """Look up the administrative district for (lat, lng) via Nominatim reverse.

    Returns district name (e.g. "Ludhiana") or None on failure. Cache-backed:
    repeated calls with the same coords (rounded) hit the local cache file.

    Nominatim's address response uses several fields that all mean roughly
    "district" depending on the country. We check in order:
      - state_district  (most reliable for India: "Ludhiana District")
      - county          (sometimes used in India)
      - city_district   (urban subdivisions)
      - city            (last resort — too coarse for rural, but better than None)
    """
    cache = _load_cache()
    key = _cache_key(lat, lng)
    if key in cache:
        cached = cache[key]
        # Cached None is a real signal: we tried this coord, it failed.
        # Don't retry within the same dev session.
        return cached if cached else None

    _wait_for_rate_limit()

    params = {
        "lat": f"{lat}",
        "lon": f"{lng}",
        "format": "json",
        "zoom": "10",  # ~district level
        "addressdetails": "1",
    }
    url = f"{NOMINATIM_REVERSE_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})

    district: Optional[str] = None
    try:
        with urllib.request.urlopen(req, timeout=NOMINATIM_TIMEOUT_SEC) as resp:
            data = json_module.loads(resp.read().decode("utf-8"))
        addr = data.get("address", {}) if isinstance(data, dict) else {}
        for field in ("state_district", "county", "city_district", "city"):
            val = addr.get(field)
            if val:
                # Strip trailing " District" / " district" — Nominatim is
                # inconsistent. We want bare names ("Ludhiana") for joining.
                district = val.removesuffix(" District").removesuffix(" district").strip()
                break
    except Exception as e:  # noqa: BLE001
        print(f"  Reverse-geocoding failed: {type(e).__name__}: {e}")

    # Cache both hits and misses (None) to avoid retrying dead coords.
    cache[key] = district
    _save_cache(cache)
    return district


# ---------- Combined resolver ----------

def resolve_location(
    image_path: Path,
    address_text: Optional[str],
) -> Optional[GeoResult]:
    """Try EXIF first, fall back to geocoding. Then reverse-geocode for district.

    Returns None if both EXIF and forward-geocoding fail. If coords are
    obtained but reverse-geocoding fails, returns the GeoResult with
    district=None — callers should treat None district as "unknown" and
    NOT fall back to ward_or_area (which is a different concept).
    """
    base: Optional[GeoResult] = extract_exif_gps(image_path)
    if base is not None:
        print(f"  GPS from EXIF: ({base.lat:.4f}, {base.lng:.4f}) conf={base.confidence}")
    elif address_text:
        base = geocode_address(address_text)
        if base is not None:
            print(f"  GPS from geocoding: ({base.lat:.4f}, {base.lng:.4f}) conf={base.confidence}")

    if base is None:
        print("  GPS: no EXIF, geocoding failed or skipped")
        return None

    district = reverse_geocode_district(base.lat, base.lng)
    if district:
        print(f"  District: {district}")
    else:
        print("  District: unresolved")

    return base._replace(district=district)


if __name__ == "__main__":
    # Smoke test CLI: python -m pipeline.geo samples/hindi_form_01.jpg
    import sys
    if len(sys.argv) != 2:
        sys.exit("Usage: python -m pipeline.geo <image_path>")
    path = Path(sys.argv[1])
    result = resolve_location(path, "Model Town, Ludhiana, Punjab, India")
    print("Result:", result)
