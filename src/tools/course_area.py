"""Deterministic course-area & mark resolver from Sailing Instructions and NOAA ENC Direct ATONs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

import httpx

from src.models.briefing import CourseAreaSpec, CourseMarkLocation
from src.tools.coordinates import extract_coordinates_from_text, geocode_venue

EARTH_MEAN_RADIUS_NM = 6371.0088 / 1.852


def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return EARTH_MEAN_RADIUS_NM * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))

HTTP_TIMEOUT_SECONDS = 10.0
ENC_CACHE_TTL_SECONDS = 30 * 24 * 3600  # 30 days
USER_AGENT = "agent-sailing-coach/1.0 (course-area-resolver)"

NOAA_ENC_HARBOUR_URL = "https://gis.charttools.noaa.gov/arcgis/rest/services/encdirect/enc_harbour/MapServer"
NOAA_ENC_APPROACH_URL = "https://gis.charttools.noaa.gov/arcgis/rest/services/encdirect/enc_approach/MapServer"

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_ENC_CACHE_DIR = PROJECT_ROOT / ".cache" / "noaa_enc"

# S-57 COLOUR codes (common marine ATON colors)
_S57_COLOR_MAP: dict[str, str] = {
    "1": "white",
    "2": "black",
    "3": "red",
    "4": "green",
    "5": "blue",
    "6": "yellow",
    "7": "grey",
    "8": "brown",
    "9": "amber",
    "11": "orange",
}

# S-57 BOYSHP codes
_S57_SHAPE_MAP: dict[str, str] = {
    "1": "conical",  # nun
    "2": "can",
    "3": "spherical",
    "4": "pillar",
    "5": "spar",
    "6": "barrel",
}

_CARDINAL_TO_DEG: dict[str, float] = {
    "n": 0.0, "north": 0.0,
    "nne": 22.5,
    "ne": 45.0, "northeast": 45.0,
    "ene": 67.5,
    "e": 90.0, "east": 90.0,
    "ese": 112.5,
    "se": 135.0, "southeast": 135.0,
    "sse": 157.5,
    "s": 180.0, "south": 180.0,
    "ssw": 202.5,
    "sw": 225.0, "southwest": 225.0,
    "wsw": 247.5,
    "w": 270.0, "west": 270.0,
    "wnw": 292.5,
    "nw": 315.0, "northwest": 315.0,
    "nnw": 337.5,
}

_QUOTED_DESIGNATOR_RE = re.compile(r'["“”\']([A-Za-z0-9]{1,6})["“”\']')
_RELATIVE_OFFSET_RE = re.compile(
    r"(?P<dist>\d+(?:\.\d+)?)\s*(?:nm|n\.?m\.?|nautical\s+miles?)\s+"
    r"(?P<dir>nne|ene|ese|sse|ssw|wsw|wnw|nnw|ne|nw|se|sw|north|south|east|west|n|s|e|w)\s+of\s+"
    r"(?P<anchor>.+?)(?:$|[,;.\n])",
    re.IGNORECASE,
)
_ATON_HINT_RE = re.compile(
    r"\b(?:green|red|yellow|white|orange|can|nun|buoy|gong|bell|beacon|daymark|channel|fl|lighted|mark)\b",
    re.IGNORECASE,
)
_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)


@dataclass
class ParsedSIMark:
    mark_id: str
    description: str
    designator: str = ""
    color: str = ""
    shape: str = ""
    is_drop_mark: bool = False
    offset_nm: float | None = None
    offset_bearing_deg: float | None = None
    offset_anchor: str = ""


def destination_lat_lon(lat: float, lon: float, distance_nm: float, bearing_deg: float) -> tuple[float, float]:
    """Compute destination (lat, lon) from origin, distance in nautical miles, and true bearing in degrees."""
    phi1 = math.radians(lat)
    lam1 = math.radians(lon)
    theta = math.radians(bearing_deg)
    delta = distance_nm / EARTH_MEAN_RADIUS_NM

    sin_phi2 = math.sin(phi1) * math.cos(delta) + math.cos(phi1) * math.sin(delta) * math.cos(theta)
    phi2 = math.asin(max(-1.0, min(1.0, sin_phi2)))
    y = math.sin(theta) * math.sin(delta) * math.cos(phi1)
    x = math.cos(delta) - math.sin(phi1) * math.sin(phi2)
    lam2 = lam1 + math.atan2(y, x)
    return round(math.degrees(phi2), 6), round(math.degrees(lam2), 6)


def compute_area_hash(spec: CourseAreaSpec) -> str:
    """Return a stable 8-character hex hash identifying a CourseAreaSpec's spatial domain."""
    key_obj = {
        "bbox": [
            round(spec.min_lon, 4),
            round(spec.min_lat, 4),
            round(spec.max_lon, 4),
            round(spec.max_lat, 4),
        ],
        "upstream_area_km2": round(spec.upstream_area_km2, 2) if spec.upstream_area_km2 is not None else None,
        "deep_channel_lag_min": round(spec.deep_channel_lag_min, 1),
    }
    digest = hashlib.sha256(json.dumps(key_obj, sort_keys=True).encode("utf-8")).hexdigest()
    return digest[:8]


def _normalize_md_table_cells(cells: list[str]) -> str:
    """Reconstruct fragmented pymupdf4llm table cells into readable text."""
    pieces = [c.strip() for c in cells if c.strip()]
    if not pieces:
        return ""
    keep_space_words = {
        "a", "an", "at", "by", "fl", "in", "is", "of", "on", "or", "to",
        "can", "nun", "red", "buoy", "mark", "west", "east", "north", "south",
        "green", "yellow", "lighted", "channel", "harbor", "approx", "near",
        "course", "marks", "start", "finish", "harbor", "river", "naval",
        "academy", "bridge", "annapolis", "drop", "dropmark", "inflatable",
    }
    out = pieces[0]
    for nxt in pieces[1:]:
        prev_word = out.split()[-1] if out.split() else ""
        nxt_first = nxt.split()[0] if nxt.split() else ""
        # Join without space if previous piece looks like a broken word fragment
        join_no_space = False
        if (
            prev_word
            and prev_word[-1].isalpha()
            and nxt[0].islower()
            and len(prev_word) >= 2
            and prev_word.lower() not in keep_space_words
            and len(nxt_first) <= 6
        ):
            join_no_space = True
        elif (
            prev_word
            and prev_word.isupper()
            and nxt_first.isupper()
            and len(prev_word) >= 2
            and prev_word.lower() not in keep_space_words
            and nxt_first.lower() not in keep_space_words
            and len(prev_word) <= 6
        ):
            join_no_space = True
        elif (
            len(prev_word) == 1
            and prev_word.upper() in ("N", "S", "R", "G")
            and nxt_first.lower() in ("e", "w", "ed", "reen")
        ):
            join_no_space = True

        out = (out + nxt) if join_no_space else (out + " " + nxt)

    # Repair known spacing quirks like 'AcademyBridge' or 'Buoy"9"' (only before opening quotes)
    out = re.sub(r"([a-z])([A-Z])", r"\1 \2", out)
    out = re.sub(r'([A-Za-z])(["“])([A-Za-z0-9])', r"\1 \2\3", out)
    out = re.sub(r"(\d)(nm\b)", r"\1 \2", out, flags=re.IGNORECASE)
    out = re.sub(r"\s+", " ", out).strip()
    return out


def _extract_color_and_shape(text: str) -> tuple[str, str]:
    lower = text.lower()
    color = ""
    for c in ("green", "red", "yellow", "orange", "white"):
        if re.search(rf"\b{c}\b", lower):
            color = c
            break
    if not color:
        if re.search(r"\bfl\s*r\b|\br\s*[\"']", lower):
            color = "red"
        elif re.search(r"\bfl\s*g\b|\bg\s*[\"']", lower):
            color = "green"
        elif re.search(r"\bfl\s*y\b|\by\s*[\"']", lower):
            color = "yellow"

    shape = ""
    if re.search(r"\bcan\b", lower):
        shape = "can"
    elif re.search(r"\bnun\b", lower):
        shape = "conical"
    elif re.search(r"\bgong\b|\bbell\b|\bpillar\b|\blighted\b|\bfl\b", lower):
        shape = "pillar"
    elif re.search(r"\bspar\b", lower):
        shape = "spar"
    return color, shape


def parse_si_marks_from_markdown(text: str, *, boat_class_focus: str | None = None) -> list[ParsedSIMark]:
    """Extract course marks (government ATONs and relative drop marks) from SI/course Markdown text."""
    body = _FRONTMATTER_RE.sub("", text or "")
    lines = body.splitlines()

    # If multi-circle SI sections mention specific classes, optionally narrow when matching headings exist
    if boat_class_focus:
        class_norm = re.sub(r"[^a-z0-9]+", "", boat_class_focus.lower())
        circle_blocks: list[tuple[str, list[str]]] = []
        cur_hdr = ""
        cur_lines: list[str] = []
        for ln in lines:
            if re.match(r"^#{1,4}\s+.*(?:circle|division|course\s+area)", ln, re.IGNORECASE):
                if cur_lines:
                    circle_blocks.append((cur_hdr, cur_lines))
                cur_hdr = ln
                cur_lines = [ln]
            else:
                cur_lines.append(ln)
        if cur_lines and circle_blocks:
            circle_blocks.append((cur_hdr, cur_lines))
            matched = [
                blk_lines
                for hdr, blk_lines in circle_blocks
                if class_norm in re.sub(r"[^a-z0-9]+", "", "\n".join(blk_lines).lower())
            ]
            if matched and len(matched) < len(circle_blocks):
                lines = [ln for blk in matched for ln in blk]

    marks: list[ParsedSIMark] = []
    seen_ids: set[str] = set()

    # 1. Parse markdown tables (handling multi-line continuation rows like AYC Frostbite SI Attachment B)
    in_marks_section = False
    pending_mark: tuple[str, list[str]] | None = None

    def _flush_pending() -> None:
        nonlocal pending_mark
        if pending_mark is None:
            return
        mid, desc_parts = pending_mark
        pending_mark = None
        desc = " ".join(p for p in desc_parts if p).strip()
        if not desc or mid.lower() in seen_ids:
            return
        # Require either ATON hint, quoted designator, or drop-mark offset description
        is_drop = bool(re.search(r"\b(?:inflatable|drop\s*mark|marksetbot|temporary)\b", desc, re.IGNORECASE))
        q_match = _QUOTED_DESIGNATOR_RE.search(desc)
        rel_match = _RELATIVE_OFFSET_RE.search(desc)
        if not (is_drop or q_match or rel_match or _ATON_HINT_RE.search(desc)):
            return

        color, shape = _extract_color_and_shape(desc)
        designator = q_match.group(1).strip() if (q_match and not is_drop) else ""
        if not designator and not is_drop and re.fullmatch(r"[A-Za-z0-9]{1,5}", mid):
            designator = mid

        off_nm: float | None = None
        off_brg: float | None = None
        off_anchor = ""
        if rel_match:
            try:
                off_nm = float(rel_match.group("dist"))
                off_brg = _CARDINAL_TO_DEG.get(rel_match.group("dir").strip().lower())
                off_anchor = rel_match.group("anchor").strip()
            except ValueError:
                pass

        seen_ids.add(mid.lower())
        marks.append(
            ParsedSIMark(
                mark_id=mid,
                description=desc,
                designator=designator,
                color=color,
                shape=shape,
                is_drop_mark=is_drop,
                offset_nm=off_nm,
                offset_bearing_deg=off_brg,
                offset_anchor=off_anchor,
            )
        )

    for raw_ln in lines:
        ln = raw_ln.strip()
        if not ln:
            continue
        if "|" in ln:
            # Skip markdown table separator rows
            if re.fullmatch(r"[\s|:\-]+", ln):
                continue
            raw_cells = [c.strip().strip("*").strip() for c in ln.strip("|").split("|")]
            joined_row = _normalize_md_table_cells(raw_cells)
            upper_joined = joined_row.upper()
            upper_compact = re.sub(r"\s+", "", upper_joined)

            if (
                "COURSEMARKS" in upper_compact
                or ("MARK" in upper_compact and ("DESCRIPTION" in upper_compact or "LOCATION" in upper_compact))
            ):
                _flush_pending()
                in_marks_section = True
                continue
            if (
                upper_compact.startswith("COURSES")
                or "HARBORSTART" in upper_compact
                or "RIVERSTART" in upper_compact
                or upper_compact.startswith("NOTE:")
            ):
                _flush_pending()
                in_marks_section = False
                continue

            if in_marks_section:
                # Find first non-empty cell index
                first_idx = next((idx for idx, c in enumerate(raw_cells) if c), None)
                if first_idx is None:
                    continue
                first_val = raw_cells[first_idx]
                # A mark ID sits in column 0 or 1 and is short (e.g. '1', 'A', '13', 'X1', 'Mark A')
                is_new_mark = (
                    first_idx <= 1
                    and len(first_val) <= 10
                    and bool(re.fullmatch(r"(?:Mark\s*)?[A-Za-z0-9\-]{1,6}", first_val, re.IGNORECASE))
                    and not re.match(r"^\d+\.\d+\s*nm", first_val, re.IGNORECASE)
                )
                if is_new_mark:
                    _flush_pending()
                    mid_clean = re.sub(r"^Mark\s*", "", first_val, flags=re.IGNORECASE).strip()
                    rest = _normalize_md_table_cells(raw_cells[first_idx + 1 :])
                    pending_mark = (mid_clean, [rest] if rest else [])
                elif pending_mark is not None:
                    cont = _normalize_md_table_cells(raw_cells[first_idx:])
                    if cont:
                        pending_mark[1].append(cont)
        else:
            _flush_pending()
            # Also handle bullet-style mark lines outside tables (e.g. "- Mark A: Green Can '7'")
            m_bullet = re.match(
                r"^[-*•]?\s*(?:Mark\s+)?(?P<id>[A-Za-z0-9]{1,5})\s*[:\-–—]\s*(?P<desc>.+)$",
                ln,
                re.IGNORECASE,
            )
            if m_bullet:
                mid = m_bullet.group("id").strip()
                desc = m_bullet.group("desc").strip()
                if mid.lower() not in seen_ids and (_QUOTED_DESIGNATOR_RE.search(desc) or _RELATIVE_OFFSET_RE.search(desc)):
                    pending_mark = (mid, [desc])
                    _flush_pending()

    _flush_pending()
    return marks


def _load_json_cache(path: Path, now: datetime, ttl_seconds: int) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return (fresh_payload, stale_payload)."""
    if not path.exists():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        fetched_raw = data.get("fetched_at")
        if isinstance(fetched_raw, str):
            fetched_dt = datetime.fromisoformat(fetched_raw)
            if fetched_dt.tzinfo is None:
                fetched_dt = fetched_dt.replace(tzinfo=now.tzinfo)
            age = (now - fetched_dt.astimezone(now.tzinfo)).total_seconds()
            if 0 <= age <= ttl_seconds:
                return data, data
        return None, data
    except Exception:
        return None, None


def _discover_enc_aton_layers(
    base_url: str,
    *,
    cache_dir: Path,
    client: httpx.Client,
    now: datetime,
    warnings: list[str],
) -> list[int]:
    """Discover NOAA ENC Direct buoy/beacon layer IDs from the MapServer directory JSON."""
    slug = hashlib.sha256(base_url.encode("utf-8")).hexdigest()[:10]
    cache_path = cache_dir / f"layers_{slug}.json"
    fresh, stale = _load_json_cache(cache_path, now, ENC_CACHE_TTL_SECONDS)
    if fresh and isinstance(fresh.get("layer_ids"), list):
        return [int(i) for i in fresh["layer_ids"]]

    try:
        resp = client.get(base_url, params={"f": "json"}, headers={"User-Agent": USER_AGENT})
        resp.raise_for_status()
        payload = resp.json()
        layers = payload.get("layers") or []
        selected: list[int] = []
        for lyr in layers:
            if not isinstance(lyr, dict):
                continue
            # Skip group parent layers that have subLayerIds
            if lyr.get("subLayerIds"):
                continue
            name = str(lyr.get("name") or "").lower()
            if any(
                kw in name
                for kw in (
                    "buoy",
                    "beacon",
                    "boylat",
                    "boyspp",
                    "boysaw",
                    "boycar",
                    "boyisd",
                    "bcnlat",
                    "bcnspp",
                    "bcnsaw",
                )
            ):
                if "point" in name or "buoy" in name or "beacon" in name or "boy" in name or "bcn" in name:
                    lid = lyr.get("id")
                    if lid is not None:
                        selected.append(int(lid))
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps({"fetched_at": now.isoformat(), "base_url": base_url, "layer_ids": selected}),
            encoding="utf-8",
        )
        return selected
    except Exception as exc:
        if stale and isinstance(stale.get("layer_ids"), list):
            warnings.append(f"NOAA ENC layer discovery failed ({exc}); using stale cache.")
            return [int(i) for i in stale["layer_ids"]]
        warnings.append(f"NOAA ENC layer discovery failed for {base_url}: {exc}")
        return []


def query_noaa_enc_atons(
    center_lat: float,
    center_lon: float,
    *,
    radius_deg: float = 0.08,
    cache_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    as_of: datetime | None = None,
    warnings: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Query NOAA ENC Direct buoys & beacons in an envelope around (center_lat, center_lon)."""
    warn_list = warnings if warnings is not None else []
    now = as_of or datetime.now().astimezone()
    eff_cache = cache_dir or DEFAULT_ENC_CACHE_DIR

    min_lon = round(center_lon - radius_deg, 3)
    max_lon = round(center_lon + radius_deg, 3)
    min_lat = round(center_lat - radius_deg, 3)
    max_lat = round(center_lat + radius_deg, 3)
    env_key = hashlib.sha256(f"{min_lon},{min_lat},{max_lon},{max_lat}".encode("utf-8")).hexdigest()[:12]
    cache_path = eff_cache / f"atons_{env_key}.json"

    fresh, stale = _load_json_cache(cache_path, now, ENC_CACHE_TTL_SECONDS)
    if fresh and isinstance(fresh.get("features"), list):
        return fresh["features"]

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True)
    features: list[dict[str, Any]] = []
    seen_coords: set[tuple[str, float, float]] = set()
    try:
        for base_url in (NOAA_ENC_HARBOUR_URL, NOAA_ENC_APPROACH_URL):
            layer_ids = _discover_enc_aton_layers(
                base_url, cache_dir=eff_cache, client=client, now=now, warnings=warn_list
            )
            if not layer_ids:
                continue
            geom = f"{min_lon},{min_lat},{max_lon},{max_lat}"
            for lid in layer_ids[:12]:
                try:
                    resp = client.get(
                        f"{base_url}/{lid}/query",
                        params={
                            "where": "1=1",
                            "geometry": geom,
                            "geometryType": "esriGeometryEnvelope",
                            "inSR": "4326",
                            "spatialRel": "esriSpatialRelIntersects",
                            "outFields": "*",
                            "outSR": "4326",
                            "f": "json",
                        },
                        headers={"User-Agent": USER_AGENT},
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                except Exception:
                    continue
                for feat in payload.get("features") or []:
                    if not isinstance(feat, dict):
                        continue
                    g = feat.get("geometry") or {}
                    attrs = feat.get("attributes") or {}
                    x = g.get("x")
                    y = g.get("y")
                    if x is None or y is None:
                        continue
                    try:
                        lon = round(float(x), 6)
                        lat = round(float(y), 6)
                    except (TypeError, ValueError):
                        continue
                    objnam = str(
                        attrs.get("OBJNAM")
                        or attrs.get("objnam")
                        or attrs.get("LNAM_REFS")
                        or attrs.get("INFORM")
                        or ""
                    ).strip()
                    key = (objnam.lower(), round(lat, 5), round(lon, 5))
                    if key in seen_coords:
                        continue
                    seen_coords.add(key)
                    features.append(
                        {
                            "objnam": objnam,
                            "inform": str(attrs.get("INFORM") or attrs.get("inform") or "").strip(),
                            "colour": str(attrs.get("COLOUR") or attrs.get("colour") or "").strip(),
                            "boyshp": str(attrs.get("BOYSHP") or attrs.get("boyshp") or "").strip(),
                            "layer_id": lid,
                            "latitude": lat,
                            "longitude": lon,
                        }
                    )
            if features:
                break

        if features:
            eff_cache.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps({"fetched_at": now.isoformat(), "features": features}),
                encoding="utf-8",
            )
            return features
        if stale and isinstance(stale.get("features"), list):
            warn_list.append("NOAA ENC ATON query returned no features; using stale local cache.")
            return stale["features"]
        return []
    except Exception as exc:
        if stale and isinstance(stale.get("features"), list):
            warn_list.append(f"NOAA ENC ATON query failed ({exc}); using stale local cache.")
            return stale["features"]
        warn_list.append(f"NOAA ENC ATON query failed: {exc}")
        return []
    finally:
        if owns_client:
            client.close()


def _match_aton_feature(
    designator: str,
    *,
    color: str = "",
    shape: str = "",
    context_text: str = "",
    features: list[dict[str, Any]],
    venue_lat: float,
    venue_lon: float,
) -> dict[str, Any] | None:
    """Deterministically score and pick the best matching NOAA ENC ATON feature."""
    desig = designator.strip().upper()
    if not desig or not features:
        return None

    context_words = {
        w.lower()
        for w in re.findall(r"[A-Za-z]{4,}", context_text)
        if w.lower() not in {"green", "yellow", "lighted", "buoy", "channel", "approx", "inflatable", "mark"}
    }

    # Regex matching the exact designator token in OBJNAM (e.g. '1SC', '13', '7', 'A', '4')
    token_re = re.compile(rf"(?<![A-Za-z0-9]){re.escape(desig)}(?![A-Za-z0-9])", re.IGNORECASE)
    # Match quoted/trailing designator like 'Annapolis Harbor Channel Lighted Buoy 9' or 'Can 1SC'
    trailing_re = re.compile(rf"(?:buoy|can|nun|daybeacon|light|mark|bell|gong|c|n|g|r|y)?\s*[\"']?{re.escape(desig)}[\"']?\s*$", re.IGNORECASE)

    best_feat: dict[str, Any] | None = None
    best_score = -1.0

    for feat in features:
        objnam = str(feat.get("objnam") or "")
        inform = str(feat.get("inform") or "")
        combined = f"{objnam} {inform}".strip()
        if not combined:
            continue
        if not token_re.search(combined):
            continue

        score = 10.0
        if trailing_re.search(objnam.strip()):
            score += 6.0

        # Color check via S-57 COLOUR codes or name text
        raw_col = str(feat.get("colour") or "")
        feat_colors = {_S57_COLOR_MAP.get(tok.strip(), tok.strip().lower()) for tok in re.split(r"[,;\s]+", raw_col) if tok.strip()}
        if color:
            if color in feat_colors or re.search(rf"\b{color}\b", combined, re.IGNORECASE):
                score += 5.0
            elif feat_colors:
                score -= 4.0

        # Shape / lighted check via S-57 BOYSHP & OBJNAM
        raw_shp = str(feat.get("boyshp") or "").strip()
        feat_shape = _S57_SHAPE_MAP.get(raw_shp, raw_shp.lower())
        is_lighted_query = bool(re.search(r"\b(?:fl|light|lighted)\b", context_text, re.IGNORECASE))
        is_lighted_feat = bool(re.search(r"\blight(?:ed)?\b", combined, re.IGNORECASE))
        if is_lighted_query:
            if is_lighted_feat:
                score += 6.0
            else:
                score -= 2.0
        if shape:
            if shape == feat_shape or re.search(rf"\b{shape}\b", combined, re.IGNORECASE):
                score += 2.5

        # Context keyword overlap (e.g. 'Annapolis', 'Severn', 'Harbor')
        lower_comb = combined.lower()
        for kw in context_words:
            if kw in lower_comb:
                score += 2.0

        # Proximity preference (closer to venue is strongly favored when multiple channels have a Buoy "7")
        dist = _haversine_nm(venue_lat, venue_lon, float(feat["latitude"]), float(feat["longitude"]))
        if dist > 8.0:
            continue
        score -= dist * 1.2

        if score > best_score:
            best_score = score
            best_feat = feat

    return best_feat if best_score >= 8.0 else None


def _load_course_area_override(regatta_dir: Path | None, boat_class_focus: str | None) -> dict[str, Any] | None:
    if regatta_dir is None:
        return None
    cfg_path = regatta_dir / "course_area_config.json"
    if not cfg_path.exists():
        return None
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        # Support optional per-class overrides under `classes`
        classes_map = raw.get("classes")
        if boat_class_focus and isinstance(classes_map, dict):
            target_norm = re.sub(r"[^a-z0-9]+", "", boat_class_focus.lower())
            for k, v in classes_map.items():
                if isinstance(v, dict) and re.sub(r"[^a-z0-9]+", "", str(k).lower()) == target_norm:
                    merged = {**raw, **v}
                    return merged
        return raw
    except Exception:
        return None


def _compute_padded_bbox(
    points: list[tuple[float, float]],
    center_lat: float,
    center_lon: float,
    *,
    min_pad_nm: float = 0.55,
    fallback_half_nm: float = 1.5,
    max_span_nm: float = 6.0,
) -> tuple[float, float, float, float]:
    """Return (min_lon, min_lat, max_lon, max_lat) padded cleanly around points."""
    cos_lat = max(0.2, math.cos(math.radians(center_lat)))
    nm_per_deg_lat = 60.0
    nm_per_deg_lon = 60.0 * cos_lat

    if len(points) >= 2:
        lats = [p[0] for p in points]
        lons = [p[1] for p in points]
        lat_span_nm = (max(lats) - min(lats)) * nm_per_deg_lat
        lon_span_nm = (max(lons) - min(lons)) * nm_per_deg_lon
        pad_lat_nm = max(min_pad_nm, 0.25 * lat_span_nm)
        pad_lon_nm = max(min_pad_nm, 0.25 * lon_span_nm)
        min_lat = min(lats) - pad_lat_nm / nm_per_deg_lat
        max_lat = max(lats) + pad_lat_nm / nm_per_deg_lat
        min_lon = min(lons) - pad_lon_nm / nm_per_deg_lon
        max_lon = max(lons) + pad_lon_nm / nm_per_deg_lon
    else:
        base_lat = points[0][0] if points else center_lat
        base_lon = points[0][1] if points else center_lon
        min_lat = base_lat - fallback_half_nm / nm_per_deg_lat
        max_lat = base_lat + fallback_half_nm / nm_per_deg_lat
        min_lon = base_lon - fallback_half_nm / nm_per_deg_lon
        max_lon = base_lon + fallback_half_nm / nm_per_deg_lon

    # Clamp overly wide spans around center to preserve DEM resolution
    mid_lat = 0.5 * (min_lat + max_lat)
    mid_lon = 0.5 * (min_lon + max_lon)
    half_lat_deg = min(0.5 * (max_lat - min_lat), (0.5 * max_span_nm) / nm_per_deg_lat)
    half_lon_deg = min(0.5 * (max_lon - min_lon), (0.5 * max_span_nm) / nm_per_deg_lon)

    return (
        round(mid_lon - half_lon_deg, 6),
        round(mid_lat - half_lat_deg, 6),
        round(mid_lon + half_lon_deg, 6),
        round(mid_lat + half_lat_deg, 6),
    )


def resolve_course_area(
    venue_lat: float,
    venue_lon: float,
    *,
    regatta_dir: Path | None = None,
    regatta_slug: str = "",
    area_name: str = "",
    city_region: str = "",
    boat_class_focus: str | None = None,
    document_texts: list[tuple[str, str, str]] | None = None,
    enc_cache_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    as_of: datetime | None = None,
) -> CourseAreaSpec:
    """Resolve a regatta's racing area bounding box and mark coordinates from SIs, NOAA ENC, and overrides.

    `document_texts` is an optional list of `(title, category, markdown_text)` tuples; if omitted and
    `regatta_dir / "md"` exists, all Markdown files there are loaded (SI/Amendment prioritized over NOR).
    """
    warnings: list[str] = []
    override = _load_course_area_override(regatta_dir, boat_class_focus)

    resolved_marks: list[CourseMarkLocation] = []
    seen_mark_keys: set[str] = set()

    # 1. Explicit override marks take highest precedence
    if override and isinstance(override.get("marks"), list):
        for raw_m in override["marks"]:
            if not isinstance(raw_m, dict):
                continue
            try:
                lat = round(float(raw_m["latitude"]), 6)
                lon = round(float(raw_m["longitude"]), 6)
            except (KeyError, TypeError, ValueError):
                continue
            mid = str(raw_m.get("mark_id") or raw_m.get("name") or "Mark").strip()
            name = str(raw_m.get("name") or f"Mark {mid}").strip()
            resolved_marks.append(
                CourseMarkLocation(
                    mark_id=mid,
                    name=name,
                    latitude=lat,
                    longitude=lon,
                    source="config_override",
                    raw_reference="course_area_config.json",
                )
            )
            seen_mark_keys.add(mid.lower())

    # 2. Gather document texts (SI / Amendment / Course docs first, NOR last)
    docs: list[tuple[str, str, str]] = []
    if document_texts is not None:
        docs = list(document_texts)
    elif regatta_dir is not None and (regatta_dir / "md").is_dir():
        for md_path in sorted((regatta_dir / "md").glob("*.md")):
            try:
                txt = md_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            lower_name = md_path.name.lower()
            if "course" in lower_name or "attachment_b" in lower_name or "si_" in lower_name or "sailing_instruction" in lower_name:
                cat = "SI"
            elif "amend" in lower_name:
                cat = "AMENDMENT"
            elif "nor" in lower_name or "notice_of_race" in lower_name:
                cat = "NOR"
            else:
                cat = "OTHER"
            docs.append((md_path.stem, cat, txt))

    cat_priority = {"SI": 0, "AMENDMENT": 1, "OTHER": 2, "NOR": 3}
    docs.sort(key=lambda item: (cat_priority.get(item[1], 2), 0 if "course" in item[0].lower() else 1, item[0]))

    # 3. Extract explicit coordinates from documents
    doc_coord_points: list[CourseMarkLocation] = []
    for idx, (title, _cat, txt) in enumerate(docs):
        for m_idx, cm in enumerate(extract_coordinates_from_text(txt)):
            dist = _haversine_nm(venue_lat, venue_lon, cm.latitude, cm.longitude)
            if dist > 12.0:
                continue
            mid = f"Coord {len(doc_coord_points) + 1}"
            # Try to extract a mark label from context (e.g. 'Mark A', 'Start', 'Finish')
            lbl_match = re.search(r"\b(Mark\s+[A-Za-z0-9]+|Start|Finish|Pin|Circle\s+[A-Za-z0-9]+)\b", cm.context, re.IGNORECASE)
            if lbl_match:
                mid = lbl_match.group(1).strip()
            if mid.lower() in seen_mark_keys:
                continue
            seen_mark_keys.add(mid.lower())
            doc_coord_points.append(
                CourseMarkLocation(
                    mark_id=mid,
                    name=mid,
                    latitude=cm.latitude,
                    longitude=cm.longitude,
                    source="document_coord",
                    raw_reference=f"{title}: {cm.raw_text}",
                )
            )
    resolved_marks.extend(doc_coord_points)

    # 4. Parse named government marks & relative drop marks from SI/course docs
    parsed_si_marks: list[ParsedSIMark] = []
    seen_parsed: set[str] = set()
    for _title, cat, txt in docs:
        if cat == "NOR" and parsed_si_marks:
            continue
        for pm in parse_si_marks_from_markdown(txt, boat_class_focus=boat_class_focus):
            if pm.mark_id.lower() not in seen_parsed and pm.mark_id.lower() not in seen_mark_keys:
                seen_parsed.add(pm.mark_id.lower())
                parsed_si_marks.append(pm)

    # Query NOAA ENC Direct ATONs only if we have named marks or relative ATON anchors to resolve
    if parsed_si_marks:
        enc_features = query_noaa_enc_atons(
            venue_lat,
            venue_lon,
            cache_dir=enc_cache_dir,
            http_client=http_client,
            as_of=as_of,
            warnings=warnings,
        )
        # First pass: resolve government ATON marks
        for pm in parsed_si_marks:
            if pm.is_drop_mark or not pm.designator:
                continue
            feat = _match_aton_feature(
                pm.designator,
                color=pm.color,
                shape=pm.shape,
                context_text=f"{area_name} {pm.description}",
                features=enc_features,
                venue_lat=venue_lat,
                venue_lon=venue_lon,
            )
            if feat is not None:
                resolved_marks.append(
                    CourseMarkLocation(
                        mark_id=pm.mark_id,
                        name=f"Mark {pm.mark_id} ({pm.description[:40]})",
                        latitude=float(feat["latitude"]),
                        longitude=float(feat["longitude"]),
                        source="noaa_enc",
                        raw_reference=str(feat.get("objnam") or pm.description),
                    )
                )
                seen_mark_keys.add(pm.mark_id.lower())

        # Second pass: resolve relative drop marks (e.g. '0.3 nm West of Fl Red "4"' or '0.1 nm SE of Naval Academy Bridge')
        # Include channel keywords from already-resolved ENC marks (e.g., 'Annapolis Harbor') so anchors match the same waterway
        matched_enc_context = " ".join(m.raw_reference for m in resolved_marks if m.source == "noaa_enc")
        geocode_cache = (regatta_dir.parent / ".geocode_cache.json") if regatta_dir is not None else None
        # Extract concise city/state hint for landmark geocoding (avoid long street/county Nominatim strings)
        short_city = ""
        if city_region:
            parts = [p.strip() for p in city_region.split(",") if p.strip()]
            # Drop street numbers/ZIPs and keep up to 2 concise place tokens
            clean_parts = [p for p in parts if not re.fullmatch(r"\d[\d\-]*", p) and "county" not in p.lower() and "street" not in p.lower() and "united states" not in p.lower()]
            short_city = ", ".join(clean_parts[-2:]) if clean_parts else city_region
        for pm in parsed_si_marks:
            if pm.mark_id.lower() in seen_mark_keys:
                continue
            if pm.offset_nm is None or pm.offset_bearing_deg is None or not pm.offset_anchor:
                continue
            anchor_lat: float | None = None
            anchor_lon: float | None = None
            anchor_ref = pm.offset_anchor

            # Try matching anchor against ENC ATON first (e.g., 'Fl Red "4"')
            q_anchor = _QUOTED_DESIGNATOR_RE.search(pm.offset_anchor)
            if q_anchor and enc_features:
                a_col, a_shp = _extract_color_and_shape(pm.offset_anchor)
                feat = _match_aton_feature(
                    q_anchor.group(1),
                    color=a_col,
                    shape=a_shp,
                    context_text=f"{area_name} {matched_enc_context} {pm.offset_anchor}",
                    features=enc_features,
                    venue_lat=venue_lat,
                    venue_lon=venue_lon,
                )
                if feat is not None:
                    anchor_lat = float(feat["latitude"])
                    anchor_lon = float(feat["longitude"])
                    anchor_ref = str(feat.get("objnam") or pm.offset_anchor)

            # Fallback: geocode named landmark (e.g., 'Naval Academy Bridge, Annapolis, Maryland')
            if anchor_lat is None or anchor_lon is None:
                q_str = f"{pm.offset_anchor}, {short_city}" if short_city else pm.offset_anchor
                geo = geocode_venue(
                    q_str,
                    cache_path=geocode_cache,
                    http_client=http_client,
                    allow_broad_fallback=False,
                )
                if geo.latitude is not None and geo.longitude is not None:
                    if _haversine_nm(venue_lat, venue_lon, geo.latitude, geo.longitude) <= 8.0:
                        anchor_lat = geo.latitude
                        anchor_lon = geo.longitude

            if anchor_lat is not None and anchor_lon is not None:
                d_lat, d_lon = destination_lat_lon(anchor_lat, anchor_lon, pm.offset_nm, pm.offset_bearing_deg)
                resolved_marks.append(
                    CourseMarkLocation(
                        mark_id=pm.mark_id,
                        name=f"Mark {pm.mark_id} ({pm.description[:40]})",
                        latitude=d_lat,
                        longitude=d_lon,
                        source="relative_offset",
                        raw_reference=f"{pm.offset_nm} nm @ {pm.offset_bearing_deg:.0f}°T from {anchor_ref}",
                    )
                )
                seen_mark_keys.add(pm.mark_id.lower())

    # 5. Compute final bounding box
    bbox_source: str = "venue_fallback"
    if override and isinstance(override.get("bbox"), list) and len(override["bbox"]) == 4:
        min_lon, min_lat, max_lon, max_lat = [round(float(v), 6) for v in override["bbox"]]
        bbox_source = "config_override"
    else:
        pts: list[tuple[float, float]] = [(m.latitude, m.longitude) for m in resolved_marks]
        # Include venue anchor if marks exist nearby so harbor start/finish is inside frame
        if pts:
            pts_with_venue = pts + [(venue_lat, venue_lon)]
            if any(m.source in ("noaa_enc", "relative_offset", "config_override") for m in resolved_marks):
                bbox_source = "si_marks"
            else:
                bbox_source = "si_coords"
            min_lon, min_lat, max_lon, max_lat = _compute_padded_bbox(pts_with_venue, venue_lat, venue_lon)
        else:
            min_lon, min_lat, max_lon, max_lat = _compute_padded_bbox([], venue_lat, venue_lon)
            bbox_source = "venue_fallback"

    eff_area_name = (
        str(override.get("area_name") or "").strip()
        if override
        else ""
    ) or area_name or city_region or regatta_slug or "Racing Area"

    upstream_override: float | None = None
    if override and override.get("upstream_area_km2") is not None:
        try:
            upstream_override = float(override["upstream_area_km2"])
        except (TypeError, ValueError):
            pass

    lag_min = 60.0
    if override and override.get("deep_channel_lag_min") is not None:
        try:
            lag_min = max(0.0, min(120.0, float(override["deep_channel_lag_min"])))
        except (TypeError, ValueError):
            pass

    spec = CourseAreaSpec(
        regatta_slug=regatta_slug or (regatta_dir.name if regatta_dir else ""),
        area_name=eff_area_name,
        boat_class_focus=boat_class_focus,
        min_lat=min_lat,
        max_lat=max_lat,
        min_lon=min_lon,
        max_lon=max_lon,
        marks=resolved_marks,
        upstream_area_km2=upstream_override,
        deep_channel_lag_min=lag_min,
        bbox_source=bbox_source,  # type: ignore[arg-type]
        warnings=warnings,
    )

    # Persist inspectable resolved course area JSON under regatta_dir
    if regatta_dir is not None and regatta_dir.is_dir():
        try:
            out_path = regatta_dir / "course_area_resolved.json"
            out_path.write_text(spec.model_dump_json(indent=2), encoding="utf-8")
        except Exception as exc:
            spec.warnings.append(f"Could not write course_area_resolved.json: {exc}")

    return spec
