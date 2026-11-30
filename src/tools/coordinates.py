import json
import re
from pathlib import Path
import httpx

from src.models.briefing import CoordinateMatch, VenueLocation

HTTP_TIMEOUT_SECONDS = 10.0
NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "agent-sailing-coach/1.0 (morning-briefing-agent)"

# Matches Degrees Decimal Minutes pairs such as:
#   38° 58.42' N, 076° 28.87' W
#   38°58.42'N / 76°28.87'W
#   N 38° 58.42' W 76° 28.87'
_DDM_PAIR_SUFFIX_RE = re.compile(
    r"(?P<lat_d>\d{1,2})\s*[°º]\s*(?P<lat_m>\d{1,2}(?:\.\d+)?)\s*['’′]?\s*(?P<lat_h>[NSns])"
    r"[\s,;/\-]+"
    r"(?P<lon_d>\d{1,3})\s*[°º]\s*(?P<lon_m>\d{1,2}(?:\.\d+)?)\s*['’′]?\s*(?P<lon_h>[EWew])"
)

_DDM_PAIR_PREFIX_RE = re.compile(
    r"(?P<lat_h>[NSns])\s*(?P<lat_d>\d{1,2})\s*[°º]\s*(?P<lat_m>\d{1,2}(?:\.\d+)?)\s*['’′]?"
    r"[\s,;/\-]+"
    r"(?P<lon_h>[EWew])\s*(?P<lon_d>\d{1,3})\s*[°º]\s*(?P<lon_m>\d{1,2}(?:\.\d+)?)\s*['’′]?"
)

# Matches Degrees Minutes Seconds pairs such as:
#   38° 58' 25.2" N, 76° 28' 52.0" W
_DMS_PAIR_RE = re.compile(
    r"(?P<lat_d>\d{1,2})\s*[°º]\s*(?P<lat_m>\d{1,2})\s*['’′]\s*(?P<lat_s>\d{1,2}(?:\.\d+)?)\s*[\"”″]?\s*(?P<lat_h>[NSns])"
    r"[\s,;/\-]+"
    r"(?P<lon_d>\d{1,3})\s*[°º]\s*(?P<lon_m>\d{1,2})\s*['’′]\s*(?P<lon_s>\d{1,2}(?:\.\d+)?)\s*[\"”″]?\s*(?P<lon_h>[EWew])"
)

# Matches signed decimal degree pairs such as:
#   38.9737, -76.4811
#   38.9737° N, 76.4811° W
_DECIMAL_PAIR_RE = re.compile(
    r"(?P<lat>[+-]?\d{1,2}\.\d{3,7})\s*[°º]?\s*(?P<lat_h>[NSns])?"
    r"\s*[,;/]\s*"
    r"(?P<lon>[+-]?\d{1,3}\.\d{3,7})\s*[°º]?\s*(?P<lon_h>[EWew])?"
)


def parse_ddm_to_decimal(degrees: float, minutes: float, hemisphere: str) -> float:
    """Convert degrees and decimal minutes to signed decimal degrees."""
    value = abs(degrees) + abs(minutes) / 60.0
    hemi = hemisphere.strip().upper()
    if hemi in ("S", "W"):
        value = -value
    elif hemi not in ("N", "E"):
        raise ValueError(f"Invalid hemisphere '{hemisphere}'; expected N, S, E, or W.")
    return round(value, 6)


def parse_dms_to_decimal(
    degrees: float, minutes: float, seconds: float, hemisphere: str
) -> float:
    """Convert degrees, minutes, and seconds to signed decimal degrees."""
    value = abs(degrees) + abs(minutes) / 60.0 + abs(seconds) / 3600.0
    hemi = hemisphere.strip().upper()
    if hemi in ("S", "W"):
        value = -value
    elif hemi not in ("N", "E"):
        raise ValueError(f"Invalid hemisphere '{hemisphere}'; expected N, S, E, or W.")
    return round(value, 6)


def _is_valid_lat_lon(lat: float, lon: float) -> bool:
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0


def _snippet(text: str, start: int, end: int, radius: int = 60) -> str:
    lo = max(0, start - radius)
    hi = min(len(text), end + radius)
    return " ".join(text[lo:hi].split())


def extract_coordinates_from_text(text: str) -> list[CoordinateMatch]:
    """Extract coordinates in DMS, DDM, or decimal format and normalize to signed decimal degrees."""
    matches: list[CoordinateMatch] = []
    seen: set[tuple[float, float]] = set()
    occupied_spans: list[tuple[int, int]] = []

    def _overlaps(span: tuple[int, int]) -> bool:
        return any(not (span[1] <= a or span[0] >= b) for a, b in occupied_spans)

    for m in _DMS_PAIR_RE.finditer(text):
        lat = parse_dms_to_decimal(
            float(m.group("lat_d")),
            float(m.group("lat_m")),
            float(m.group("lat_s")),
            m.group("lat_h"),
        )
        lon = parse_dms_to_decimal(
            float(m.group("lon_d")),
            float(m.group("lon_m")),
            float(m.group("lon_s")),
            m.group("lon_h"),
        )
        if _is_valid_lat_lon(lat, lon) and (lat, lon) not in seen:
            seen.add((lat, lon))
            occupied_spans.append(m.span())
            matches.append(
                CoordinateMatch(
                    raw_text=m.group(0).strip(),
                    latitude=lat,
                    longitude=lon,
                    context=_snippet(text, m.start(), m.end()),
                )
            )

    for pattern in (_DDM_PAIR_SUFFIX_RE, _DDM_PAIR_PREFIX_RE):
        for m in pattern.finditer(text):
            if _overlaps(m.span()):
                continue
            lat = parse_ddm_to_decimal(
                float(m.group("lat_d")), float(m.group("lat_m")), m.group("lat_h")
            )
            lon = parse_ddm_to_decimal(
                float(m.group("lon_d")), float(m.group("lon_m")), m.group("lon_h")
            )
            if _is_valid_lat_lon(lat, lon) and (lat, lon) not in seen:
                seen.add((lat, lon))
                occupied_spans.append(m.span())
                matches.append(
                    CoordinateMatch(
                        raw_text=m.group(0).strip(),
                        latitude=lat,
                        longitude=lon,
                        context=_snippet(text, m.start(), m.end()),
                    )
                )

    for m in _DECIMAL_PAIR_RE.finditer(text):
        if _overlaps(m.span()):
            continue
        lat = float(m.group("lat"))
        lon = float(m.group("lon"))
        lat_h = (m.group("lat_h") or "").upper()
        lon_h = (m.group("lon_h") or "").upper()
        if lat_h == "S":
            lat = -abs(lat)
        elif lat_h == "N":
            lat = abs(lat)
        if lon_h == "W":
            lon = -abs(lon)
        elif lon_h == "E":
            lon = abs(lon)
        lat = round(lat, 6)
        lon = round(lon, 6)
        # Require either hemisphere markers or a negative sign / plausible geo precision to avoid version numbers
        if not (lat_h or lon_h or m.group("lat").startswith(("-", "+")) or m.group("lon").startswith(("-", "+"))):
            continue
        if _is_valid_lat_lon(lat, lon) and (lat, lon) not in seen:
            seen.add((lat, lon))
            occupied_spans.append(m.span())
            matches.append(
                CoordinateMatch(
                    raw_text=m.group(0).strip(),
                    latitude=lat,
                    longitude=lon,
                    context=_snippet(text, m.start(), m.end()),
                )
            )

    return matches


def _load_geocode_cache(cache_path: Path | None) -> dict[str, dict]:
    if not cache_path or not cache_path.exists():
        return {}
    try:
        return json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_geocode_cache(cache_path: Path | None, cache: dict[str, dict]) -> None:
    if not cache_path:
        return
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, indent=2), encoding="utf-8")


def geocode_venue(
    query: str,
    cache_path: Path | None = None,
    http_client: httpx.Client | None = None,
) -> VenueLocation:
    """Resolve a venue/location query to signed decimal lat/lon using OpenStreetMap Nominatim.

    Enforces a strict 10s HTTP timeout and supports optional local JSON caching.
    """
    cleaned_query = " ".join(query.strip().split())
    if not cleaned_query:
        return VenueLocation(venue_name="", coordinate_source="unresolved")

    cache_key = cleaned_query.lower()
    cache = _load_geocode_cache(cache_path)
    if cache_key in cache:
        return VenueLocation.model_validate(cache[cache_key])

    params = {"q": cleaned_query, "format": "json", "limit": 1}
    headers = {"User-Agent": USER_AGENT}

    try:
        if http_client is not None:
            response = http_client.get(NOMINATIM_SEARCH_URL, params=params, headers=headers)
        else:
            with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True) as client:
                response = client.get(NOMINATIM_SEARCH_URL, params=params, headers=headers)
        response.raise_for_status()
        results = response.json()
    except Exception:
        return VenueLocation(
            venue_name=cleaned_query,
            city_region=cleaned_query,
            coordinate_source="unresolved",
        )

    if not results:
        return VenueLocation(
            venue_name=cleaned_query,
            city_region=cleaned_query,
            coordinate_source="unresolved",
        )

    top = results[0]
    lat = round(float(top["lat"]), 6)
    lon = round(float(top["lon"]), 6)
    display_name = str(top.get("display_name", cleaned_query))

    venue = VenueLocation(
        venue_name=cleaned_query,
        city_region=display_name,
        latitude=lat,
        longitude=lon,
        coordinate_source="geocoded",
    )
    cache[cache_key] = venue.model_dump()
    _save_geocode_cache(cache_path, cache)
    return venue
