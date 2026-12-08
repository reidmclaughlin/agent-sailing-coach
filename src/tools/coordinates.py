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


_ADMIN_PREFIX_RE = re.compile(
    r"^(?:City|Town|Village|Borough|Township|Municipality)\s+of\s+",
    re.IGNORECASE,
)
_COUNTY_SEGMENT_RE = re.compile(r"\b(?:County|Parish)\s*$", re.IGNORECASE)
_POSTAL_CODE_SEGMENT_RE = re.compile(
    r"^(?:\d{5}(?:-\d{4})?|[A-Z]\d[A-Z]\s*\d[A-Z]\d|[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})$",
    re.IGNORECASE,
)
_TRAILING_US_ZIP_RE = re.compile(r"\s+\d{5}(?:-\d{4})?$")
_US_COUNTRY_TOKENS = {
    "united states",
    "united states of america",
    "usa",
    "u.s.a.",
    "us",
    "u.s.",
}
_STREET_ADDRESS_RE = re.compile(r"^\d+\s+\S")


def _build_geocode_fallback_queries(
    query: str,
    *,
    allow_broad_fallback: bool = True,
) -> list[str]:
    """Build an ordered, deduplicated list of progressively simplified Nominatim queries.

    Handles verbose administrative queries such as:
    'Sarasota Sailing Squadron, City of Sarasota, Sarasota County, Florida, 34236, United States'
    by stripping administrative noise ('City of ...', county, postal codes) before optionally
    falling back to city/region level while never collapsing to a single state or country.
    """
    cleaned_query = " ".join(query.strip().split())
    if not cleaned_query:
        return []

    candidates: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        norm = " ".join(candidate.strip().split())
        if not norm:
            return
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            candidates.append(norm)

    _add(cleaned_query)

    parts = [p.strip() for p in cleaned_query.split(",") if p.strip()]
    if len(parts) < 2:
        return candidates

    cleaned_parts: list[str] = []
    for raw_part in parts:
        part = _ADMIN_PREFIX_RE.sub("", raw_part).strip()
        if not part:
            continue
        if _COUNTY_SEGMENT_RE.search(part):
            continue
        if _POSTAL_CODE_SEGMENT_RE.fullmatch(part):
            continue
        part = _TRAILING_US_ZIP_RE.sub("", part).strip()
        if not part:
            continue
        if cleaned_parts and cleaned_parts[-1].lower() == part.lower():
            continue
        cleaned_parts.append(part)

    if not cleaned_parts:
        return candidates

    us_country: str | None = None
    core = list(cleaned_parts)
    if len(core) >= 2 and core[-1].lower() in _US_COUNTRY_TOKENS:
        us_country = core[-1]
        core = core[:-1]

    if not core:
        return candidates

    # 1. Administratively cleaned full query (without 'City of ', county, or ZIP)
    _add(", ".join(core))

    # 2. If segment 1 is a street address (e.g., "Club, 1717 Ken Thompson Pkwy, Sarasota, FL"),
    #    try the street address directly as well as Club + city + state.
    if len(core) >= 4 and _STREET_ADDRESS_RE.match(core[1]):
        _add(", ".join(core[1:]))
        _add(", ".join([core[0], *core[2:]]))

    # 3. POI + state/region (helps when OSM places a club on an island/unincorporated area)
    if len(core) >= 3 and not _STREET_ADDRESS_RE.match(core[0]):
        if us_country or len(core) == 3:
            _add(f"{core[0]}, {core[-1]}")
        elif len(core) >= 4:
            _add(f"{core[0]}, {core[-2]}, {core[-1]}")

    # 4. Broad city/region fallback (only when allowed; always keep >= 2 geographic parts)
    if allow_broad_fallback and len(core) >= 3:
        for start in range(1, len(core) - 1):
            tail = core[start:]
            if len(tail) >= 2:
                _add(", ".join(tail))

    return candidates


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
    *,
    allow_broad_fallback: bool = True,
) -> VenueLocation:
    """Resolve a venue/location query to signed decimal lat/lon using OpenStreetMap Nominatim.

    Enforces a strict 10s HTTP timeout, supports optional local JSON caching, and
    progressively simplifies verbose queries when Nominatim returns no exact match.
    """
    cleaned_query = " ".join(query.strip().split())
    if not cleaned_query:
        return VenueLocation(venue_name="", coordinate_source="unresolved")

    cache_key = cleaned_query.lower()
    cache = _load_geocode_cache(cache_path)
    if cache_key in cache:
        return VenueLocation.model_validate(cache[cache_key])

    candidates = _build_geocode_fallback_queries(
        cleaned_query,
        allow_broad_fallback=allow_broad_fallback,
    )
    headers = {"User-Agent": USER_AGENT}
    owned_client: httpx.Client | None = None
    network_failed = False

    try:
        for candidate in candidates:
            cand_key = candidate.lower()
            if cand_key in cache:
                cached = VenueLocation.model_validate(cache[cand_key])
                resolved = cached.model_copy(update={"venue_name": cleaned_query})
                if not network_failed and cache_key != cand_key:
                    cache[cache_key] = resolved.model_dump()
                    _save_geocode_cache(cache_path, cache)
                return resolved

            if network_failed:
                continue

            params = {"q": candidate, "format": "json", "limit": 1}
            try:
                client = http_client
                if client is None:
                    if owned_client is None:
                        owned_client = httpx.Client(
                            timeout=HTTP_TIMEOUT_SECONDS,
                            follow_redirects=True,
                        )
                    client = owned_client
                response = client.get(NOMINATIM_SEARCH_URL, params=params, headers=headers)
                response.raise_for_status()
                results = response.json()
            except Exception:
                network_failed = True
                continue

            if not results:
                continue

            top = results[0]
            lat = round(float(top["lat"]), 6)
            lon = round(float(top["lon"]), 6)
            display_name = str(top.get("display_name", candidate))

            matched_venue = VenueLocation(
                venue_name=candidate,
                city_region=display_name,
                latitude=lat,
                longitude=lon,
                coordinate_source="geocoded",
            )
            resolved = matched_venue.model_copy(update={"venue_name": cleaned_query})
            cache[cand_key] = matched_venue.model_dump()
            if cache_key != cand_key:
                cache[cache_key] = resolved.model_dump()
            _save_geocode_cache(cache_path, cache)
            return resolved
    finally:
        if owned_client is not None:
            owned_client.close()

    return VenueLocation(
        venue_name=cleaned_query,
        city_region=cleaned_query,
        coordinate_source="unresolved",
    )
