"""Deterministic Vakaros Atlas GPS/IMU telemetry ingestion, segmentation, and race analytics."""

from __future__ import annotations

import csv
import json
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from src.models.briefing import (
    BriefingPhase,
    CourseAreaSpec,
    CourseMarkLocation,
    RaceTelemetryBriefing,
    TelemetryChartPoint,
    TelemetryDockBreak,
    TelemetryLegSummary,
    TelemetryManeuver,
    TelemetryMarkRounding,
    TelemetryRaceSummary,
    TelemetryStartMetrics,
)
from src.tools.boats import boat_folder_slug, normalize_alnum

_EARTH_RADIUS_M = 6_371_000.0
_METERS_PER_NM = 1852.0

_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "timestamp": ("timestamp", "time", "utc_time", "datetime", "iso_time"),
    "latitude": ("latitude", "lat"),
    "longitude": ("longitude", "lon", "lng"),
    "sog_kts": ("sog_kts", "sog", "speed_kts", "sog_kn", "speed"),
    "cog": ("cog", "cog_true", "course"),
    "hdg_true": ("hdg_true", "hdg", "heading", "heading_true"),
    "heel": ("heel", "heel_deg", "roll"),
    "trim": ("trim", "trim_deg", "pitch"),
}


@dataclass
class ParsedTelemetryTrack:
    """Vectorized raw Vakaros track arrays in local venue timezone."""

    source_path: Path
    timezone: str
    race_date: str
    epoch_sec: np.ndarray  # float64 UTC epoch seconds
    lat: np.ndarray  # float64 degrees
    lon: np.ndarray  # float64 degrees
    sog_kts: np.ndarray  # float64 knots
    cog: np.ndarray  # float64 degrees true [0, 360)
    hdg_true: np.ndarray  # float64 degrees true [0, 360)
    heel: np.ndarray  # float64 degrees
    trim: np.ndarray  # float64 degrees
    sample_rate_hz: float
    step_dist_nm: np.ndarray  # float64 nautical miles per step (index 0 = 0)
    drift_deg: np.ndarray  # float64 signed COG - HDG in [-180, 180]


@dataclass
class SICourseDefinition:
    """Course sequence parsed from SI Attachment B / course markdown tables."""

    course_name: str
    start_mark_hint: str
    marks: list[str]
    approx_distance_nm: float | None = None


def _parse_iso_timestamp(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", text):
        text = text[:-5] + text[-5:-2] + ":" + text[-2:]
    return datetime.fromisoformat(text)


def _format_local_iso(epoch_s: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(float(epoch_s), tz=tz).isoformat(timespec="seconds")


def _format_local_hms(epoch_s: float, tz: ZoneInfo) -> str:
    dt = datetime.fromtimestamp(float(epoch_s), tz=tz)
    tz_abbr = dt.tzname() or ""
    return f"{dt.strftime('%H:%M:%S')} {tz_abbr}".strip()


def _format_local_hm(epoch_s: float, tz: ZoneInfo) -> str:
    dt = datetime.fromtimestamp(float(epoch_s), tz=tz)
    tz_abbr = dt.tzname() or ""
    return f"{dt.strftime('%H:%M')} {tz_abbr}".strip()


def _haversine_m_vec(
    lat1: np.ndarray | float,
    lon1: np.ndarray | float,
    lat2: np.ndarray | float,
    lon2: np.ndarray | float,
) -> np.ndarray:
    p1 = np.radians(lat1)
    p2 = np.radians(lat2)
    dp = p2 - p1
    dl = np.radians(lon2) - np.radians(lon1)
    a = np.sin(dp * 0.5) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl * 0.5) ** 2
    return 2.0 * _EARTH_RADIUS_M * np.arcsin(np.clip(np.sqrt(a), 0.0, 1.0))


def _ang_diff_deg(a: np.ndarray | float, b: np.ndarray | float) -> np.ndarray | float:
    return (a - b + 180.0) % 360.0 - 180.0


def _circular_mean_deg(angles: np.ndarray) -> float:
    if angles.size == 0:
        return 0.0
    rad = np.radians(angles)
    s = float(np.mean(np.sin(rad)))
    c = float(np.mean(np.cos(rad)))
    return float((math.degrees(math.atan2(s, c)) + 360.0) % 360.0)


def _resolve_columns(fieldnames: list[str] | None) -> dict[str, str] | None:
    if not fieldnames:
        return None
    lower_map = {f.strip().lower(): f for f in fieldnames if f}
    resolved: dict[str, str] = {}
    for canonical, aliases in _COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in lower_map:
                resolved[canonical] = lower_map[alias]
                break
    required = ("timestamp", "latitude", "longitude", "sog_kts")
    if any(req not in resolved for req in required):
        return None
    return resolved


def inspect_vakaros_csv_date(path: Path, timezone_name: str = "America/New_York") -> str | None:
    """Quickly inspect a CSV file header and first valid timestamp to return its local ISO date."""
    try:
        tz = ZoneInfo(timezone_name)
    except Exception:
        tz = ZoneInfo("America/New_York")
    try:
        with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
            reader = csv.DictReader(f)
            cols = _resolve_columns(reader.fieldnames)
            if not cols:
                return None
            ts_col = cols["timestamp"]
            for row in reader:
                raw_ts = (row.get(ts_col) or "").strip()
                if not raw_ts:
                    continue
                dt = _parse_iso_timestamp(raw_ts).astimezone(tz)
                return dt.date().isoformat()
    except Exception:
        return None
    return None


def parse_vakaros_csv(
    path: Path,
    timezone_name: str = "America/New_York",
) -> ParsedTelemetryTrack:
    """Parse a Vakaros Atlas CSV export into vectorized NumPy arrays."""
    try:
        tz = ZoneInfo(timezone_name)
    except Exception:
        tz = ZoneInfo("America/New_York")

    epochs: list[float] = []
    lats: list[float] = []
    lons: list[float] = []
    sogs: list[float] = []
    cogs: list[float] = []
    hdgs: list[float] = []
    heels: list[float] = []
    trims: list[float] = []

    with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.DictReader(f)
        cols = _resolve_columns(reader.fieldnames)
        if not cols:
            raise ValueError(f"File '{path.name}' does not have required Vakaros CSV columns.")

        for row in reader:
            try:
                raw_ts = (row.get(cols["timestamp"]) or "").strip()
                if not raw_ts:
                    continue
                dt = _parse_iso_timestamp(raw_ts)
                lat_v = float(row[cols["latitude"]])
                lon_v = float(row[cols["longitude"]])
                sog_v = float(row[cols["sog_kts"]])
                cog_v = float(row[cols["cog"]]) if "cog" in cols and row.get(cols["cog"], "").strip() else 0.0
                hdg_v = (
                    float(row[cols["hdg_true"]])
                    if "hdg_true" in cols and row.get(cols["hdg_true"], "").strip()
                    else cog_v
                )
                heel_v = float(row[cols["heel"]]) if "heel" in cols and row.get(cols["heel"], "").strip() else 0.0
                trim_v = float(row[cols["trim"]]) if "trim" in cols and row.get(cols["trim"], "").strip() else 0.0
            except (ValueError, KeyError, TypeError):
                continue

            epochs.append(dt.timestamp())
            lats.append(lat_v)
            lons.append(lon_v)
            sogs.append(max(0.0, sog_v))
            cogs.append(cog_v % 360.0)
            hdgs.append(hdg_v % 360.0)
            heels.append(heel_v)
            trims.append(trim_v)

    if len(epochs) < 10:
        raise ValueError(f"File '{path.name}' contains too few valid telemetry samples ({len(epochs)}).")

    epoch_arr = np.asarray(epochs, dtype=np.float64)
    order = np.argsort(epoch_arr, kind="mergesort")
    epoch_arr = epoch_arr[order]
    lat_arr = np.asarray(lats, dtype=np.float64)[order]
    lon_arr = np.asarray(lons, dtype=np.float64)[order]
    sog_arr = np.asarray(sogs, dtype=np.float64)[order]
    cog_arr = np.asarray(cogs, dtype=np.float64)[order]
    hdg_arr = np.asarray(hdgs, dtype=np.float64)[order]
    heel_arr = np.asarray(heels, dtype=np.float64)[order]
    trim_arr = np.asarray(trims, dtype=np.float64)[order]

    diffs = np.diff(epoch_arr)
    pos_diffs = diffs[diffs > 0.01]
    median_dt = float(np.median(pos_diffs)) if pos_diffs.size > 0 else 0.5
    sample_rate_hz = round(1.0 / median_dt, 2) if median_dt > 0 else 2.0

    step_m = np.zeros_like(epoch_arr)
    if epoch_arr.size > 1:
        raw_step = _haversine_m_vec(lat_arr[:-1], lon_arr[:-1], lat_arr[1:], lon_arr[1:])
        # Guard against single-sample GPS teleports (> 40 m/s)
        dt_safe = np.maximum(diffs, 0.1)
        valid_step = (raw_step / dt_safe) < 40.0
        step_m[1:] = np.where(valid_step, raw_step, 0.0)
    step_nm = step_m / _METERS_PER_NM

    drift_arr = np.asarray(_ang_diff_deg(cog_arr, hdg_arr), dtype=np.float64)
    local_start_date = datetime.fromtimestamp(float(epoch_arr[0]), tz=tz).date().isoformat()

    return ParsedTelemetryTrack(
        source_path=path,
        timezone=timezone_name,
        race_date=local_start_date,
        epoch_sec=epoch_arr,
        lat=lat_arr,
        lon=lon_arr,
        sog_kts=sog_arr,
        cog=cog_arr,
        hdg_true=hdg_arr,
        heel=heel_arr,
        trim=trim_arr,
        sample_rate_hz=sample_rate_hz,
        step_dist_nm=step_nm,
        drift_deg=drift_arr,
    )


def find_sidecar_for_csv(csv_path: Path) -> Path | None:
    """Locate an optional JSON sidecar alongside a telemetry CSV (`<stem>.meta.json` or `<stem>.json`)."""
    candidates = [
        csv_path.with_suffix(".meta.json"),
        csv_path.with_suffix(".json"),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def load_sidecar_config(sidecar_path: Path | None) -> dict[str, Any]:
    """Load and lightly validate an optional telemetry sidecar JSON file."""
    if sidecar_path is None or not sidecar_path.is_file():
        return {}
    try:
        data = json.loads(sidecar_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _parse_sidecar_time(raw: str, race_date: str, tz: ZoneInfo) -> float | None:
    text = (raw or "").strip()
    if not text:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}[T\s]", text):
        try:
            dt = _parse_iso_timestamp(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            return dt.timestamp()
        except Exception:
            return None
    m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?", text)
    if m:
        hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
        try:
            d = date.fromisoformat(race_date)
            dt = datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=tz)
            return dt.timestamp()
        except Exception:
            return None
    return None


def _load_course_marks(regatta_dir: Path) -> list[CourseMarkLocation]:
    resolved_path = regatta_dir / "course_area_resolved.json"
    if not resolved_path.is_file():
        return []
    try:
        spec = CourseAreaSpec.model_validate_json(resolved_path.read_text(encoding="utf-8"))
        return list(spec.marks)
    except Exception:
        return []


def _parse_si_courses(regatta_dir: Path) -> list[SICourseDefinition]:
    """Parse standard course tables (like AYC Frostbite SI Attachment B) from regatta `md/`."""
    md_dir = regatta_dir / "md"
    if not md_dir.is_dir():
        return []
    courses: list[SICourseDefinition] = []
    start_hint = ""
    for md_file in sorted(md_dir.glob("*.md")):
        if "course" not in md_file.name.lower() and "si" not in md_file.name.lower():
            continue
        try:
            text = md_file.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for line in text.splitlines():
            if "|" not in line:
                continue
            cells = [re.sub(r"\*+", "", c).strip() for c in line.strip().strip("|").split("|")]
            if not cells:
                continue
            joined = " ".join(cells).upper()
            if "START AT" in joined or "START NEAR" in joined:
                m_hint = re.search(r"START\s+(?:AT|NEAR)\s+([A-Z0-9]+)", joined)
                if m_hint:
                    start_hint = m_hint.group(1)
                continue
            if len(cells) >= 4 and re.fullmatch(r"[A-Z]{1,2}", cells[0]) and cells[1].lower() == "start":
                marks: list[str] = []
                approx_nm: float | None = None
                for c in cells[2:]:
                    cl = c.lower()
                    if not cl or cl == "finish":
                        continue
                    m_nm = re.search(r"(\d+(?:\.\d+)?)\s*nm", cl)
                    if m_nm:
                        approx_nm = float(m_nm.group(1))
                        continue
                    # Strip rounding side suffix 'p' or 's' (e.g., 13s -> 13, X2p -> X2)
                    m_mk = re.fullmatch(r"([A-Za-z0-9]+?)[psPS]?", c)
                    if m_mk:
                        marks.append(m_mk.group(1).upper())
                if marks:
                    courses.append(
                        SICourseDefinition(
                            course_name=f"Course {cells[0]}",
                            start_mark_hint=start_hint,
                            marks=marks,
                            approx_distance_nm=approx_nm,
                        )
                    )
    return courses


def _detect_dock_breaks(
    track: ParsedTelemetryTrack,
    tz: ZoneInfo,
    *,
    sog_threshold: float = 0.35,
    min_duration_sec: float = 60.0,
    merge_gap_sec: float = 90.0,
) -> tuple[list[tuple[int, int]], list[TelemetryDockBreak]]:
    """Detect stationary/dock intervals (returning index ranges and summary models)."""
    is_stat = track.sog_kts < sog_threshold
    raw_ranges: list[tuple[int, int]] = []
    start_idx: int | None = None
    n = track.epoch_sec.size
    for i in range(n):
        if is_stat[i]:
            if start_idx is None:
                start_idx = i
        else:
            if start_idx is not None:
                dur = float(track.epoch_sec[i - 1] - track.epoch_sec[start_idx])
                if dur >= min_duration_sec:
                    raw_ranges.append((start_idx, i - 1))
                start_idx = None
    if start_idx is not None:
        dur = float(track.epoch_sec[n - 1] - track.epoch_sec[start_idx])
        if dur >= min_duration_sec:
            raw_ranges.append((start_idx, n - 1))

    # Merge nearby stationary intervals (e.g., brief GPS jitter at the dock)
    merged: list[tuple[int, int]] = []
    for s_i, e_i in raw_ranges:
        if merged and (track.epoch_sec[s_i] - track.epoch_sec[merged[-1][1]]) <= merge_gap_sec:
            merged[-1] = (merged[-1][0], e_i)
        else:
            merged.append((s_i, e_i))

    breaks: list[TelemetryDockBreak] = []
    for s_i, e_i in merged:
        dur_min = round(float(track.epoch_sec[e_i] - track.epoch_sec[s_i]) / 60.0, 1)
        mid = (s_i + e_i) // 2
        breaks.append(
            TelemetryDockBreak(
                start_local_label=_format_local_hm(track.epoch_sec[s_i], tz),
                end_local_label=_format_local_hm(track.epoch_sec[e_i], tz),
                duration_min=dur_min,
                latitude=round(float(track.lat[mid]), 5),
                longitude=round(float(track.lon[mid]), 5),
            )
        )
    return merged, breaks


def _turn_angle_near_idx(
    track: ParsedTelemetryTrack,
    idx: int,
    half_window_sec: float = 45.0,
) -> float:
    """Return max sustained heading change (deg) around `idx` within +/- `half_window_sec`."""
    ep = float(track.epoch_sec[idx])
    lo = int(np.searchsorted(track.epoch_sec, ep - half_window_sec))
    hi = min(track.epoch_sec.size - 1, int(np.searchsorted(track.epoch_sec, ep + half_window_sec)))
    if hi - lo < 8:
        return 0.0
    sr = max(0.5, track.sample_rate_hz)
    span = max(3, int(round(10.0 * sr)))
    before_hi = max(lo + 1, min(idx, lo + span))
    after_lo = min(hi - 1, max(idx, hi - span))
    hb = _circular_mean_deg(track.hdg_true[lo:before_hi])
    ha = _circular_mean_deg(track.hdg_true[after_lo : hi + 1])
    return abs(float(_ang_diff_deg(ha, hb)))


def _detect_mark_passages(
    track: ParsedTelemetryTrack,
    marks: list[CourseMarkLocation],
    start_idx: int,
    end_idx: int,
) -> list[dict[str, Any]]:
    """Find closest approach events for every resolved course mark within [start_idx, end_idx]."""
    if not marks or end_idx <= start_idx:
        return []
    sub_lat = track.lat[start_idx : end_idx + 1]
    sub_lon = track.lon[start_idx : end_idx + 1]
    events: list[dict[str, Any]] = []

    for m in marks:
        # Inflatable dropmarks resolved via relative offset are approximate (~0.1-0.3 nm)
        is_approx = m.source == "relative_offset"
        thresh_m = 350.0 if is_approx else 160.0
        dists = _haversine_m_vec(sub_lat, sub_lon, m.latitude, m.longitude)
        in_zone = False
        zone_start = -1
        best_d = 1e9
        best_rel = -1

        def _record_zone(z_start: int, z_end: int, b_rel: int, b_d: float) -> None:
            abs_i = start_idx + b_rel
            turn_deg = _turn_angle_near_idx(track, abs_i, half_window_sec=60.0 if is_approx else 45.0)
            if is_approx and z_end > z_start:
                # For approximate inflatable dropmarks, snap rounding to the sharpest turn inside the zone
                sr = max(0.5, track.sample_rate_hz)
                step = max(1, int(round(3.0 * sr)))
                best_turn = turn_deg
                best_turn_idx = abs_i
                for rel_cand in range(z_start, z_end + 1, step):
                    c_abs = start_idx + rel_cand
                    c_turn = _turn_angle_near_idx(track, c_abs, half_window_sec=35.0)
                    if c_turn > best_turn:
                        best_turn = c_turn
                        best_turn_idx = c_abs
                if best_turn >= 55.0:
                    abs_i = best_turn_idx
                    turn_deg = best_turn
            events.append(
                {
                    "idx": abs_i,
                    "epoch": float(track.epoch_sec[abs_i]),
                    "mark_id": m.mark_id.upper(),
                    "mark_name": m.name or f"Mark {m.mark_id}",
                    "distance_m": round(b_d, 1),
                    "turn_deg": round(turn_deg, 1),
                    "sog_kts": round(float(track.sog_kts[abs_i]), 2),
                    "hdg_true": round(float(track.hdg_true[abs_i]), 1),
                    "lat": float(m.latitude),
                    "lon": float(m.longitude),
                }
            )

        for rel_i in range(dists.size):
            d = float(dists[rel_i])
            if d <= thresh_m:
                if not in_zone:
                    in_zone = True
                    zone_start = rel_i
                    best_d = d
                    best_rel = rel_i
                elif d < best_d:
                    best_d = d
                    best_rel = rel_i
            else:
                if in_zone and best_rel >= 0:
                    _record_zone(zone_start, rel_i - 1, best_rel, best_d)
                    in_zone = False
                    best_rel = -1
        if in_zone and best_rel >= 0:
            _record_zone(zone_start, dists.size - 1, best_rel, best_d)

    events.sort(key=lambda e: e["idx"])
    return events


def _match_si_course_in_session(
    passages: list[dict[str, Any]],
    si_courses: list[SICourseDefinition],
) -> tuple[SICourseDefinition | None, list[dict[str, Any]]]:
    """Match an ordered SI course sequence against mark passages inside one on-water session.

    Prefer courses whose marks are genuinely rounded (turn_deg >= 35°) rather than sailed straight
    past, taking the LAST valid passage of each earlier mark to exclude pre-race warm-up loops.
    """
    best_course: SICourseDefinition | None = None
    best_matched: list[dict[str, Any]] = []
    best_score: tuple[int, int, float] = (-1, -1, -1e9)

    for course in si_courses:
        seq = [mk.upper() for mk in course.marks]
        if len(seq) < 2:
            continue
        last_candidates = [p for p in passages if p["mark_id"] == seq[-1]]
        for last_ev in reversed(last_candidates):
            chain: list[dict[str, Any]] = [last_ev]
            ok = True
            for mk in reversed(seq[:-1]):
                nxt = chain[-1]
                cands = [
                    p
                    for p in passages
                    if p["mark_id"] == mk
                    and 90.0 <= (nxt["epoch"] - p["epoch"]) <= 2700.0
                ]
                if not cands:
                    ok = False
                    break
                # Prefer latest candidate with an actual rounding turn if multiple exist near each other
                turning_cands = [p for p in cands if float(p.get("turn_deg", 0.0)) >= 35.0]
                chain.append(turning_cands[-1] if turning_cands else cands[-1])
            if not ok:
                continue
            chain.reverse()
            rounded_count = sum(1 for ev in chain if float(ev.get("turn_deg", 0.0)) >= 35.0)
            total_dist = sum(float(ev["distance_m"]) for ev in chain)
            score = (rounded_count, len(chain), -total_dist)
            if score > best_score:
                best_score = score
                best_course = course
                best_matched = chain
    return best_course, best_matched


def _estimate_race_start_idx(
    track: ParsedTelemetryTrack,
    session_start: int,
    first_mark_idx: int,
    passages: list[dict[str, Any]],
    start_mark_hint: str,
    scheduled_start_epoch: float | None = None,
) -> int:
    """Estimate race start index prior to the first rounded mark."""
    # If scheduled start falls reasonably (3 to 28 min) before first mark rounding, anchor near it
    if scheduled_start_epoch is not None:
        dt_to_mark = float(track.epoch_sec[first_mark_idx] - scheduled_start_epoch)
        if 180.0 <= dt_to_mark <= 1680.0:
            idx = int(np.searchsorted(track.epoch_sec, scheduled_start_epoch))
            idx = max(session_start, min(idx, first_mark_idx - 10))
            return idx

    # Otherwise look for the last passage near the start mark hint (e.g., Mark 1) 3-25 min before first mark
    if start_mark_hint:
        hint_cands = [
            p
            for p in passages
            if p["mark_id"] == start_mark_hint.upper()
            and 180.0 <= (track.epoch_sec[first_mark_idx] - p["epoch"]) <= 1500.0
        ]
        if hint_cands:
            return max(session_start, int(hint_cands[-1]["idx"]))

    # Fallback: ~10 minutes prior to first mark (bounded by session_start)
    target_ep = float(track.epoch_sec[first_mark_idx] - 600.0)
    idx = int(np.searchsorted(track.epoch_sec, target_ep))
    return max(session_start, min(idx, first_mark_idx - 10))


def _estimate_race_finish_idx(
    track: ParsedTelemetryTrack,
    last_mark_idx: int,
    session_end: int,
    passages: list[dict[str, Any]],
    start_mark_hint: str,
) -> int:
    """Estimate race finish index after the final turning mark.

    Detects either:
    1. A sharp course reversal (> 105° sustained) after sailing past the harbor entrance/start mark
       (classic finish-then-turn-back-to-dock signature, e.g., Spa Creek finish off AYC).
    2. Sustained slowdown (< 1.4 kt for 20s) after at least 3 minutes on the final leg.
    """
    min_finish_epoch = float(track.epoch_sec[last_mark_idx] + 180.0)
    # If we pass the harbor entrance / start mark hint after last mark, finish is after that
    after_hint_idx = last_mark_idx
    if start_mark_hint:
        after_cands = [
            p
            for p in passages
            if p["mark_id"] == start_mark_hint.upper() and p["idx"] > last_mark_idx + 20
        ]
        if after_cands:
            after_hint_idx = int(after_cands[0]["idx"])
            min_finish_epoch = max(min_finish_epoch, float(track.epoch_sec[after_hint_idx] + 60.0))

    # Establish dominant final-leg heading after last mark (or after start_mark_hint)
    ref_end = min(session_end, after_hint_idx + 180)
    if ref_end > after_hint_idx + 10:
        leg_hdg = _circular_mean_deg(track.hdg_true[after_hint_idx : ref_end])
    else:
        leg_hdg = float(track.hdg_true[last_mark_idx])

    # Scan for a sustained reversal (> 105° from final-leg heading for >= 15s)
    win = max(10, int(round(15.0 * track.sample_rate_hz)))
    scan_start = int(np.searchsorted(track.epoch_sec, min_finish_epoch))
    for i in range(max(last_mark_idx + 20, scan_start), max(last_mark_idx + 21, session_end - win)):
        cur_hdg = _circular_mean_deg(track.hdg_true[i : i + win])
        if abs(float(_ang_diff_deg(cur_hdg, leg_hdg))) >= 105.0:
            # Step back slightly to the turn onset (furthest point before turning back)
            return max(last_mark_idx + 10, i - int(round(10.0 * track.sample_rate_hz)))

    # Fallback: sustained low speed (< 1.2 kt for 25s)
    slow_win = max(15, int(round(25.0 * track.sample_rate_hz)))
    for i in range(max(last_mark_idx + 20, scan_start), max(last_mark_idx + 21, session_end - slow_win)):
        if float(np.mean(track.sog_kts[i : i + slow_win])) < 1.2:
            return i

    return session_end


def _detect_maneuvers_in_window(
    track: ParsedTelemetryTrack,
    start_idx: int,
    end_idx: int,
    tz: ZoneInfo,
    roundings: list[TelemetryMarkRounding],
) -> list[TelemetryManeuver]:
    """Detect tacks, gybes, mark roundings, and course changes within [start_idx, end_idx]."""
    sr = max(0.5, track.sample_rate_hz)
    pre_s = max(4, int(round(8.0 * sr)))
    pre_e = max(2, int(round(2.0 * sr)))
    post_s = max(4, int(round(5.0 * sr)))
    post_e = max(8, int(round(13.0 * sr)))
    cooldown = max(15, int(round(22.0 * sr)))
    recov_horizon = max(20, int(round(30.0 * sr)))
    step = max(1, int(round(1.0 * sr)))

    race_start_ep = float(track.epoch_sec[start_idx])
    maneuvers: list[TelemetryManeuver] = []

    i = start_idx + pre_s
    limit = end_idx - post_e
    while i < limit:
        h_before = _circular_mean_deg(track.hdg_true[i - pre_s : i - pre_e])
        h_after = _circular_mean_deg(track.hdg_true[i + post_s : i + post_e])
        dh = float(_ang_diff_deg(h_after, h_before))
        sog_before = float(np.mean(track.sog_kts[i - pre_s : i - pre_e]))
        if abs(dh) >= 50.0 and sog_before >= 1.8:
            # Refine peak turn center within ±6s
            best_i = i
            best_abs_dh = abs(dh)
            refine_span = max(2, int(round(6.0 * sr)))
            for cand in range(i, min(limit, i + refine_span), step):
                hb = _circular_mean_deg(track.hdg_true[cand - pre_s : cand - pre_e])
                ha = _circular_mean_deg(track.hdg_true[cand + post_s : cand + post_e])
                cdh = abs(float(_ang_diff_deg(ha, hb)))
                if cdh > best_abs_dh:
                    best_abs_dh = cdh
                    best_i = cand

            h_before = _circular_mean_deg(track.hdg_true[best_i - pre_s : best_i - pre_e])
            h_after = _circular_mean_deg(track.hdg_true[best_i + post_s : best_i + post_e])
            dh = float(_ang_diff_deg(h_after, h_before))
            sog_before = float(np.mean(track.sog_kts[best_i - pre_s : best_i - pre_e]))
            sog_after = float(np.mean(track.sog_kts[best_i + post_s : best_i + post_e]))
            win_lo = max(start_idx, best_i - int(round(3.0 * sr)))
            win_hi = min(end_idx + 1, best_i + int(round(12.0 * sr)))
            min_rel = int(np.argmin(track.sog_kts[win_lo:win_hi]))
            min_idx = win_lo + min_rel
            sog_min = float(track.sog_kts[min_idx])
            speed_loss = max(0.0, round(sog_before - sog_min, 2))

            # Recovery time: seconds from min_idx until SOG returns >= 90% of sog_before
            recov_sec: float | None = None
            target_sog = 0.90 * sog_before
            rec_end = min(end_idx, min_idx + recov_horizon)
            for k in range(min_idx, rec_end + 1):
                if float(track.sog_kts[k]) >= target_sog:
                    recov_sec = round(float(track.epoch_sec[k] - track.epoch_sec[min_idx]), 1)
                    break

            heel_before = float(np.mean(track.heel[best_i - pre_s : best_i - pre_e]))
            heel_after = float(np.mean(track.heel[best_i + post_s : best_i + post_e]))
            ev_ep = float(track.epoch_sec[best_i])

            # Classify maneuver type
            matched_mark = ""
            for rnd in roundings:
                if abs((race_start_ep + rnd.elapsed_sec) - ev_ep) <= 45.0:
                    matched_mark = rnd.mark_id
                    break

            if matched_mark:
                mtype = "mark_rounding"
            elif (heel_before * heel_after < 0) and (abs(heel_before) >= 1.2 or abs(heel_after) >= 1.2):
                # Distinguish upwind tack (larger turn or heel/speed loss) vs downwind gybe
                if abs(dh) >= 70.0 or max(abs(heel_before), abs(heel_after)) >= 4.0:
                    mtype = "tack"
                else:
                    mtype = "gybe"
            elif abs(dh) >= 75.0 and speed_loss >= 0.6:
                mtype = "tack"
            else:
                mtype = "course_change"

            # Avoid double-logging two halves of the same mark rounding
            if (
                mtype == "mark_rounding"
                and maneuvers
                and maneuvers[-1].maneuver_type == "mark_rounding"
                and maneuvers[-1].mark_id == matched_mark
                and abs((ev_ep - race_start_ep) - maneuvers[-1].elapsed_sec) <= 45.0
            ):
                prev = maneuvers[-1]
                maneuvers[-1] = prev.model_copy(
                    update={
                        "hdg_after": round(h_after, 1),
                        "turn_angle_deg": round(float(_ang_diff_deg(h_after, prev.hdg_before)), 1),
                        "min_sog_kts": round(min(prev.min_sog_kts, sog_min), 2),
                        "exit_sog_kts": round(sog_after, 2),
                        "speed_loss_kts": round(max(0.0, prev.entry_sog_kts - min(prev.min_sog_kts, sog_min)), 2),
                        "heel_after": round(heel_after, 1),
                    }
                )
                i = best_i + cooldown
                continue

            maneuvers.append(
                TelemetryManeuver(
                    timestamp=_format_local_iso(ev_ep, tz),
                    local_time_label=_format_local_hms(ev_ep, tz),
                    elapsed_sec=round(ev_ep - race_start_ep, 1),
                    maneuver_type=mtype,
                    mark_id=matched_mark,
                    hdg_before=round(h_before, 1),
                    hdg_after=round(h_after, 1),
                    turn_angle_deg=round(dh, 1),
                    entry_sog_kts=round(sog_before, 2),
                    min_sog_kts=round(sog_min, 2),
                    exit_sog_kts=round(sog_after, 2),
                    speed_loss_kts=speed_loss,
                    recovery_sec=recov_sec,
                    heel_before=round(heel_before, 1),
                    heel_after=round(heel_after, 1),
                )
            )
            i = best_i + cooldown
        else:
            i += step

    return maneuvers


def _compute_start_metrics(
    track: ParsedTelemetryTrack,
    start_idx: int,
    tz: ZoneInfo,
) -> TelemetryStartMetrics:
    start_ep = float(track.epoch_sec[start_idx])
    pre_idx = int(np.searchsorted(track.epoch_sec, start_ep - 60.0))
    post30_idx = min(track.epoch_sec.size - 1, int(np.searchsorted(track.epoch_sec, start_ep + 30.0)))
    near_lo = max(0, int(np.searchsorted(track.epoch_sec, start_ep - 5.0)))
    near_hi = min(track.epoch_sec.size, int(np.searchsorted(track.epoch_sec, start_ep + 5.0)) + 1)
    p30_lo = max(0, post30_idx - 4)
    p30_hi = min(track.epoch_sec.size, post30_idx + 5)

    sog_start = float(np.mean(track.sog_kts[near_lo:near_hi]))
    sog_p30 = float(np.mean(track.sog_kts[p30_lo:p30_hi]))
    pre_slice = track.sog_kts[pre_idx : max(pre_idx + 1, start_idx + 1)]
    pre_min = float(np.min(pre_slice))
    pre_max = float(np.max(pre_slice))
    hdg_start = _circular_mean_deg(track.hdg_true[near_lo:near_hi])

    drift_slice = track.drift_deg[near_lo:near_hi]
    sog_near = track.sog_kts[near_lo:near_hi]
    valid_drift = drift_slice[sog_near >= 1.5]
    drift_start = round(float(np.median(valid_drift)), 1) if valid_drift.size > 0 else None

    # Heuristic start anomaly check (-30s to +45s)
    anom_lo = max(0, int(np.searchsorted(track.epoch_sec, start_ep - 30.0)))
    anom_hi = min(track.epoch_sec.size - 1, int(np.searchsorted(track.epoch_sec, start_ep + 45.0)))
    min_near_start = float(np.min(track.sog_kts[anom_lo : anom_hi + 1]))
    # Check for sharp heading reversal (> 110°) near start window
    hdg_span = track.hdg_true[anom_lo : anom_hi + 1]
    sharp_reversal = False
    if hdg_span.size > 20:
        d_from_start = np.abs(np.asarray(_ang_diff_deg(hdg_span, hdg_start), dtype=np.float64))
        sharp_reversal = bool(np.max(d_from_start) >= 115.0 and min_near_start <= 1.6)

    anomaly_flag = ""
    if sharp_reversal:
        anomaly_flag = "Possible OCS / Dip-Back Signature (sharp turn + slowdown near start)"
    elif sog_start < 2.0:
        anomaly_flag = "Slow Start (< 2.0 kt across line)"

    return TelemetryStartMetrics(
        start_timestamp=_format_local_iso(start_ep, tz),
        local_start_label=_format_local_hms(start_ep, tz),
        sog_at_start_kts=round(sog_start, 2),
        pre_start_min_sog_kts=round(pre_min, 2),
        pre_start_max_sog_kts=round(pre_max, 2),
        sog_plus_30s_kts=round(sog_p30, 2),
        accel_30s_kts=round(sog_p30 - sog_start, 2),
        hdg_at_start=round(hdg_start, 1),
        drift_at_start_deg=drift_start,
        anomaly_flag=anomaly_flag,
    )


def _build_race_summary(
    track: ParsedTelemetryTrack,
    *,
    race_index: int,
    race_label: str,
    start_idx: int,
    end_idx: int,
    tz: ZoneInfo,
    course_name: str = "",
    matched_mark_events: list[dict[str, Any]] | None = None,
    detection_source: str = "auto",
    target_speed_kts: float | None = None,
    notes: str = "",
) -> TelemetryRaceSummary:
    """Compute complete deterministic per-race, leg-by-leg, maneuver, and chart metrics."""
    s_ep = float(track.epoch_sec[start_idx])
    e_ep = float(track.epoch_sec[end_idx])
    dur_sec = max(1.0, e_ep - s_ep)

    sog = track.sog_kts[start_idx : end_idx + 1]
    heel = track.heel[start_idx : end_idx + 1]
    trim = track.trim[start_idx : end_idx + 1]
    drift = track.drift_deg[start_idx : end_idx + 1]
    step_nm = track.step_dist_nm[start_idx + 1 : end_idx + 1]
    dist_nm = float(np.sum(step_nm))

    # Build mark rounding models strictly inside (start_idx, end_idx)
    roundings: list[TelemetryMarkRounding] = []
    rounding_indices: list[tuple[int, str]] = []
    for ev in (matched_mark_events or []):
        idx = int(ev["idx"])
        if start_idx + 5 < idx < end_idx - 5:
            roundings.append(
                TelemetryMarkRounding(
                    mark_id=str(ev["mark_id"]),
                    mark_name=str(ev.get("mark_name") or f"Mark {ev['mark_id']}"),
                    timestamp=_format_local_iso(track.epoch_sec[idx], tz),
                    local_time_label=_format_local_hms(track.epoch_sec[idx], tz),
                    elapsed_sec=round(float(track.epoch_sec[idx] - s_ep), 1),
                    distance_m=round(float(ev.get("distance_m", 0.0)), 1),
                    sog_kts=round(float(track.sog_kts[idx]), 2),
                    hdg_true=round(float(track.hdg_true[idx]), 1),
                )
            )
            rounding_indices.append((idx, f"Mark {ev['mark_id']}"))
    roundings.sort(key=lambda r: r.elapsed_sec)
    rounding_indices.sort(key=lambda pair: pair[0])

    maneuvers = _detect_maneuvers_in_window(track, start_idx, end_idx, tz, roundings)
    start_metrics = _compute_start_metrics(track, start_idx, tz)

    # Split into legs
    waypoints: list[tuple[int, str]] = [(start_idx, "Start")] + rounding_indices + [(end_idx, "Finish")]
    legs: list[TelemetryLegSummary] = []
    total_rhumb_nm = 0.0
    for leg_num in range(1, len(waypoints)):
        l_start, from_lbl = waypoints[leg_num - 1]
        l_end, to_lbl = waypoints[leg_num]
        if l_end <= l_start:
            continue
        lsog = track.sog_kts[l_start : l_end + 1]
        lheel = track.heel[l_start : l_end + 1]
        ltrim = track.trim[l_start : l_end + 1]
        ldrift = track.drift_deg[l_start : l_end + 1]
        ldist = float(np.sum(track.step_dist_nm[l_start + 1 : l_end + 1]))
        rhumb = float(
            _haversine_m_vec(
                track.lat[l_start],
                track.lon[l_start],
                track.lat[l_end],
                track.lon[l_end],
            )
            / _METERS_PER_NM
        )
        total_rhumb_nm += rhumb
        ratio = round(ldist / rhumb, 2) if rhumb >= 0.05 else None
        l_valid_drift = ldrift[lsog >= 1.5]
        med_drift = round(float(np.median(l_valid_drift)), 1) if l_valid_drift.size > 0 else None
        pct_tgt = (
            round(float(np.mean(lsog >= target_speed_kts) * 100.0), 1)
            if target_speed_kts is not None
            else None
        )
        l_start_el = float(track.epoch_sec[l_start] - s_ep)
        l_end_el = float(track.epoch_sec[l_end] - s_ep)
        leg_man_cnt = sum(1 for m in maneuvers if l_start_el <= m.elapsed_sec <= l_end_el and m.maneuver_type != "mark_rounding")
        legs.append(
            TelemetryLegSummary(
                leg_number=leg_num,
                leg_label=f"{from_lbl} → {to_lbl}",
                start_time_label=_format_local_hms(track.epoch_sec[l_start], tz),
                end_time_label=_format_local_hms(track.epoch_sec[l_end], tz),
                duration_sec=round(float(track.epoch_sec[l_end] - track.epoch_sec[l_start]), 1),
                distance_sailed_nm=round(ldist, 2),
                rhumb_distance_nm=round(rhumb, 2) if rhumb >= 0.01 else None,
                distance_ratio=ratio,
                avg_sog_kts=round(float(np.mean(lsog)), 2),
                p90_sog_kts=round(float(np.percentile(lsog, 90)), 2),
                max_sog_kts=round(float(np.max(lsog)), 2),
                pct_above_target=pct_tgt,
                avg_abs_heel_deg=round(float(np.mean(np.abs(lheel))), 1),
                p90_abs_heel_deg=round(float(np.percentile(np.abs(lheel), 90)), 1),
                avg_trim_deg=round(float(np.mean(ltrim)), 2),
                median_drift_deg=med_drift,
                maneuvers_count=leg_man_cnt,
            )
        )

    # Board / heel splits (|heel| >= 2.0 deg)
    neg_mask = heel <= -2.0
    pos_mask = heel >= 2.0
    board_total = int(np.sum(neg_mask) + np.sum(pos_mask))
    port_pct = round(float(np.sum(neg_mask) / board_total * 100.0), 1) if board_total > 0 else 0.0
    stbd_pct = round(float(np.sum(pos_mask) / board_total * 100.0), 1) if board_total > 0 else 0.0
    port_sog = round(float(np.mean(sog[neg_mask])), 2) if np.any(neg_mask) else None
    stbd_sog = round(float(np.mean(sog[pos_mask])), 2) if np.any(pos_mask) else None

    valid_drift = drift[sog >= 1.5]
    med_abs_drift = round(float(np.median(np.abs(valid_drift))), 1) if valid_drift.size > 0 else None
    max_abs_drift = round(float(np.percentile(np.abs(valid_drift), 95)), 1) if valid_drift.size > 0 else None

    tacks = [m for m in maneuvers if m.maneuver_type == "tack"]
    gybes = [m for m in maneuvers if m.maneuver_type == "gybe"]
    avg_tack_loss = round(sum(m.speed_loss_kts for m in tacks) / len(tacks), 2) if tacks else None
    tack_recovs = [m.recovery_sec for m in tacks if m.recovery_sec is not None]
    avg_tack_recov = round(sum(tack_recovs) / len(tack_recovs), 1) if tack_recovs else None

    # Downsampled chart series (~140-180 points max for snappy interactive SVG tooltips)
    n_pts = end_idx - start_idx + 1
    stride = max(1, int(math.ceil(n_pts / 160)))
    chart_points: list[TelemetryChartPoint] = []
    for k in range(start_idx, end_idx + 1, stride):
        k_end = min(end_idx + 1, k + stride)
        mid_k = (k + k_end - 1) // 2
        el = float(track.epoch_sec[mid_k] - s_ep)
        # Find active leg label
        active_leg = legs[-1].leg_label if legs else race_label
        for leg_i in range(1, len(waypoints)):
            if waypoints[leg_i - 1][0] <= mid_k <= waypoints[leg_i][0]:
                active_leg = f"{waypoints[leg_i - 1][1]} → {waypoints[leg_i][1]}"
                break
        seg_sog = track.sog_kts[k:k_end]
        seg_drift = track.drift_deg[k:k_end]
        vd = seg_drift[seg_sog >= 1.5]
        chart_points.append(
            TelemetryChartPoint(
                elapsed_sec=round(el, 1),
                local_time_label=_format_local_hms(track.epoch_sec[mid_k], tz),
                sog_kts=round(float(np.mean(seg_sog)), 2),
                hdg_true=round(_circular_mean_deg(track.hdg_true[k:k_end]), 1),
                cog=round(_circular_mean_deg(track.cog[k:k_end]), 1),
                drift_deg=round(float(np.median(vd)), 1) if vd.size > 0 else None,
                heel=round(float(np.mean(track.heel[k:k_end])), 1),
                trim=round(float(np.mean(track.trim[k:k_end])), 2),
                leg_label=active_leg,
                latitude=round(float(track.lat[mid_k]), 6),
                longitude=round(float(track.lon[mid_k]), 6),
            )
        )

    pct_above = (
        round(float(np.mean(sog >= target_speed_kts) * 100.0), 1)
        if target_speed_kts is not None
        else None
    )
    overall_ratio = round(dist_nm / total_rhumb_nm, 2) if total_rhumb_nm >= 0.1 else None

    return TelemetryRaceSummary(
        race_index=race_index,
        race_label=race_label,
        course_name=course_name,
        marks_sequence=[r.mark_id for r in roundings],
        detection_source="sidecar" if detection_source == "sidecar" else "auto",
        start_timestamp=_format_local_iso(s_ep, tz),
        finish_timestamp=_format_local_iso(e_ep, tz),
        start_local_label=_format_local_hms(s_ep, tz),
        finish_local_label=_format_local_hms(e_ep, tz),
        duration_sec=round(dur_sec, 1),
        distance_sailed_nm=round(dist_nm, 2),
        rhumb_distance_nm=round(total_rhumb_nm, 2) if total_rhumb_nm >= 0.05 else None,
        distance_ratio=overall_ratio,
        avg_sog_kts=round(float(np.mean(sog)), 2),
        p90_sog_kts=round(float(np.percentile(sog, 90)), 2),
        max_sog_kts=round(float(np.max(sog)), 2),
        target_speed_kts=target_speed_kts,
        pct_above_target=pct_above,
        avg_abs_heel_deg=round(float(np.mean(np.abs(heel))), 1),
        p90_abs_heel_deg=round(float(np.percentile(np.abs(heel), 90)), 1),
        port_board_pct=port_pct,
        stbd_board_pct=stbd_pct,
        port_avg_sog_kts=port_sog,
        stbd_avg_sog_kts=stbd_sog,
        avg_trim_deg=round(float(np.mean(trim)), 2),
        median_abs_drift_deg=med_abs_drift,
        max_abs_drift_deg=max_abs_drift,
        tacks_count=len(tacks),
        gybes_count=len(gybes),
        roundings_count=len(roundings),
        avg_tack_speed_loss_kts=avg_tack_loss,
        avg_tack_recovery_sec=avg_tack_recov,
        start_metrics=start_metrics,
        mark_roundings=roundings,
        legs=legs,
        maneuvers=maneuvers,
        chart_points=chart_points,
        notes=notes,
    )


def _extract_scheduled_start_epoch(
    race_date: str,
    first_warning_time: str | None,
    tz: ZoneInfo,
    *,
    appendix_u_offset_min: int = 3,
) -> float | None:
    if not first_warning_time:
        return None
    base = _parse_sidecar_time(first_warning_time, race_date, tz)
    if base is None:
        return None
    return base + appendix_u_offset_min * 60.0


def analyze_vakaros_track(
    track: ParsedTelemetryTrack,
    *,
    regatta_dir: Path,
    boat_name: str,
    sidecar: dict[str, Any] | None = None,
    sidecar_filename: str = "",
    first_warning_time: str | None = None,
    prior_races_completed: int | None = None,
    target_speed_kts: float | None = None,
) -> tuple[RaceTelemetryBriefing, list[tuple[int, int, TelemetryRaceSummary]]]:
    """Run full deterministic race segmentation and metric computation on a parsed Vakaros track.

    Returns `(briefing_model, race_index_slices)` where each slice `(start_idx, end_idx, race_summary)`
    allows the track map renderer to plot the exact high-res 2 Hz GPS polyline for each race.
    """
    tz = ZoneInfo(track.timezone)
    sc = sidecar or {}
    marks = _load_course_marks(regatta_dir)
    si_courses = _parse_si_courses(regatta_dir)
    warnings: list[str] = []

    eff_target_speed: float | None = target_speed_kts
    if eff_target_speed is None and isinstance(sc.get("target_speed_kts"), (int, float)):
        eff_target_speed = float(sc["target_speed_kts"])

    break_ranges, dock_breaks = _detect_dock_breaks(track, tz)
    major_breaks = [
        (s_i, e_i)
        for s_i, e_i in break_ranges
        if (track.epoch_sec[e_i] - track.epoch_sec[s_i]) >= 600.0
    ]

    races: list[TelemetryRaceSummary] = []
    race_slices: list[tuple[int, int, TelemetryRaceSummary]] = []
    race_num_base = prior_races_completed if (prior_races_completed is not None and prior_races_completed >= 0) else 0

    def _default_race_label(idx_1based: int) -> str:
        if race_num_base > 0:
            return f"Race {race_num_base + idx_1based}"
        return f"Race {idx_1based}"

    # 1. Explicit sidecar races override auto-detection
    sidecar_races = sc.get("races") if isinstance(sc.get("races"), list) else []
    if sidecar_races:
        for idx_1, rdef in enumerate(sidecar_races, start=1):
            if not isinstance(rdef, dict):
                continue
            s_ep = _parse_sidecar_time(str(rdef.get("start_time") or ""), track.race_date, tz)
            e_ep = _parse_sidecar_time(str(rdef.get("finish_time") or ""), track.race_date, tz)
            if s_ep is None or e_ep is None or e_ep <= s_ep:
                warnings.append(f"Sidecar race #{idx_1} skipped: invalid start_time or finish_time.")
                continue
            s_idx = max(0, min(track.epoch_sec.size - 2, int(np.searchsorted(track.epoch_sec, s_ep))))
            e_idx = max(s_idx + 1, min(track.epoch_sec.size - 1, int(np.searchsorted(track.epoch_sec, e_ep))))
            passages = _detect_mark_passages(track, marks, s_idx, e_idx)
            # Filter to sidecar marks if explicitly listed
            sc_marks = [str(m).upper() for m in (rdef.get("marks") or [])]
            if sc_marks:
                filtered_passages: list[dict[str, Any]] = []
                last_idx = s_idx
                for mk in sc_marks:
                    cands = [p for p in passages if p["mark_id"] == mk and p["idx"] > last_idx]
                    if cands:
                        # Pick closest passage after previous mark
                        best = min(cands, key=lambda p: p["distance_m"])
                        filtered_passages.append(best)
                        last_idx = best["idx"]
                passages = filtered_passages
            r_target = (
                float(rdef["target_speed_kts"])
                if isinstance(rdef.get("target_speed_kts"), (int, float))
                else eff_target_speed
            )
            summary = _build_race_summary(
                track,
                race_index=idx_1,
                race_label=str(rdef.get("race_label") or _default_race_label(idx_1)),
                start_idx=s_idx,
                end_idx=e_idx,
                tz=tz,
                course_name=str(rdef.get("course_name") or ""),
                matched_mark_events=passages,
                detection_source="sidecar",
                target_speed_kts=r_target,
                notes=str(rdef.get("notes") or ""),
            )
            races.append(summary)
            race_slices.append((s_idx, e_idx, summary))
    else:
        # 2. Automatic segmentation: split into active on-water sessions around major breaks (>= 10 min)
        sessions: list[tuple[int, int]] = []
        cursor = 0
        for b_s, b_e in major_breaks:
            if b_s - cursor >= 120:
                sessions.append((cursor, b_s))
            cursor = b_e + 1
        if track.epoch_sec.size - 1 - cursor >= 120:
            sessions.append((cursor, track.epoch_sec.size - 1))
        if not sessions:
            sessions = [(0, track.epoch_sec.size - 1)]

        sched_start_ep = _extract_scheduled_start_epoch(track.race_date, first_warning_time, tz)

        for sess_idx, (sess_s, sess_e) in enumerate(sessions, start=1):
            # Trim stationary edges inside session
            moving = np.where(track.sog_kts[sess_s : sess_e + 1] >= 1.0)[0]
            if moving.size < 60:
                continue
            act_s = sess_s + int(moving[0])
            act_e = sess_s + int(moving[-1])
            if (track.epoch_sec[act_e] - track.epoch_sec[act_s]) < 240.0:
                continue

            passages = _detect_mark_passages(track, marks, act_s, act_e)
            matched_course, matched_events = _match_si_course_in_session(passages, si_courses)

            if matched_course is not None and matched_events:
                r_start = _estimate_race_start_idx(
                    track,
                    act_s,
                    int(matched_events[0]["idx"]),
                    passages,
                    matched_course.start_mark_hint,
                    scheduled_start_epoch=sched_start_ep if sess_idx == 1 else None,
                )
                r_end = _estimate_race_finish_idx(
                    track,
                    int(matched_events[-1]["idx"]),
                    act_e,
                    passages,
                    matched_course.start_mark_hint,
                )
                c_name = matched_course.course_name
                r_events = matched_events
            elif len(passages) >= 2:
                # Deduplicate consecutive hits of the same mark and take main active loop
                dedup: list[dict[str, Any]] = []
                for p in passages:
                    if not dedup or dedup[-1]["mark_id"] != p["mark_id"]:
                        dedup.append(p)
                    elif p["distance_m"] < dedup[-1]["distance_m"]:
                        dedup[-1] = p
                r_start = act_s
                r_end = act_e
                c_name = "Detected Mark Course"
                r_events = dedup
            else:
                r_start = act_s
                r_end = act_e
                c_name = "Open-Water Session"
                r_events = passages

            idx_1 = len(races) + 1
            summary = _build_race_summary(
                track,
                race_index=idx_1,
                race_label=_default_race_label(idx_1),
                start_idx=r_start,
                end_idx=r_end,
                tz=tz,
                course_name=c_name,
                matched_mark_events=r_events,
                detection_source="auto",
                target_speed_kts=eff_target_speed,
            )
            races.append(summary)
            race_slices.append((r_start, r_end, summary))

    # Aggregate session-wide racing KPIs
    rec_start_iso = _format_local_iso(track.epoch_sec[0], tz)
    rec_end_iso = _format_local_iso(track.epoch_sec[-1], tz)
    rec_dur_min = round(float(track.epoch_sec[-1] - track.epoch_sec[0]) / 60.0, 1)
    total_dist_nm = round(float(np.sum(track.step_dist_nm)), 2)

    active_racing_sec = sum(r.duration_sec for r in races)
    racing_dist_nm = round(sum(r.distance_sailed_nm for r in races), 2)
    if races:
        weighted_sog = sum(r.avg_sog_kts * r.duration_sec for r in races) / max(1.0, active_racing_sec)
        max_sog = max(r.max_sog_kts for r in races)
    else:
        moving_sog = track.sog_kts[track.sog_kts >= 0.5]
        weighted_sog = float(np.mean(moving_sog)) if moving_sog.size > 0 else 0.0
        max_sog = float(np.max(track.sog_kts))

    total_maneuvers = sum(r.tacks_count + r.gybes_count for r in races)
    all_tacks = [m for r in races for m in r.maneuvers if m.maneuver_type == "tack"]
    overall_tack_loss = (
        round(sum(m.speed_loss_kts for m in all_tacks) / len(all_tacks), 2)
        if all_tacks
        else None
    )
    drift_peaks = [r.max_abs_drift_deg for r in races if r.max_abs_drift_deg is not None]
    peak_abs_drift = round(max(drift_peaks), 1) if drift_peaks else None

    briefing = RaceTelemetryBriefing(
        source_system="Vakaros Atlas",
        boat_name=boat_name,
        race_date=track.race_date,
        timezone=track.timezone,
        source_files=[track.source_path.name],
        sidecar_used=bool(sidecar_filename and sc),
        sidecar_file=sidecar_filename if sc else "",
        recording_start=rec_start_iso,
        recording_end=rec_end_iso,
        recording_duration_min=rec_dur_min,
        sample_rate_hz=track.sample_rate_hz,
        total_samples=int(track.epoch_sec.size),
        total_distance_nm=total_dist_nm,
        active_racing_min=round(active_racing_sec / 60.0, 1),
        racing_distance_nm=racing_dist_nm,
        overall_avg_sog_kts=round(weighted_sog, 2),
        overall_max_sog_kts=round(max_sog, 2),
        total_maneuvers=total_maneuvers,
        avg_tack_speed_loss_kts=overall_tack_loss,
        peak_abs_drift_deg=peak_abs_drift,
        target_speed_kts=eff_target_speed,
        dock_breaks=dock_breaks,
        races=races,
        warnings=warnings,
    )
    return briefing, race_slices


def discover_telemetry_files(
    regatta_dir: Path,
    boat_name: str,
    target_date: str | None = None,
    timezone_name: str = "America/New_York",
    explicit_file: Path | None = None,
) -> tuple[list[Path], list[str]]:
    """Strictly discover telemetry CSV files belonging ONLY to `boat_name` matching `target_date`."""
    warnings: list[str] = []
    if explicit_file is not None:
        p = Path(explicit_file)
        if not p.is_file():
            warnings.append(f"Explicit telemetry file not found: {p}")
            return [], warnings
        csv_date = inspect_vakaros_csv_date(p, timezone_name=timezone_name)
        if csv_date is None:
            warnings.append(f"Explicit telemetry file '{p.name}' is not a valid Vakaros CSV.")
            return [], warnings
        if target_date and csv_date > target_date:
            warnings.append(f"Telemetry file '{p.name}' ({csv_date}) is after target date {target_date} and was excluded.")
            return [], warnings
        return [p], warnings

    slug = boat_folder_slug(boat_name)
    boat_tel_dir = regatta_dir / "telemetry" / slug
    if not boat_tel_dir.is_dir():
        return [], warnings

    matched: list[Path] = []
    for p in sorted(boat_tel_dir.iterdir()):
        if not p.is_file() or p.suffix.lower() != ".csv" or p.name.startswith((".", "_")):
            continue
        csv_date = inspect_vakaros_csv_date(p, timezone_name=timezone_name)
        if csv_date is None:
            warnings.append(f"Skipped '{p.name}' in telemetry/{slug}/: unrecognized CSV format.")
            continue
        if target_date:
            if csv_date == target_date:
                matched.append(p)
        else:
            matched.append(p)
    return matched, warnings


def build_llm_telemetry_payload(briefing: RaceTelemetryBriefing) -> dict[str, Any]:
    """Build a compact, token-efficient summary dict for Gemini (excluding 5s chart arrays)."""
    races_out: list[dict[str, Any]] = []
    for r in briefing.races:
        races_out.append(
            {
                "race_label": r.race_label,
                "course_name": r.course_name,
                "marks_sequence": r.marks_sequence,
                "detection_source": r.detection_source,
                "start_local": r.start_local_label,
                "finish_local": r.finish_local_label,
                "duration_min": round(r.duration_sec / 60.0, 1),
                "distance_sailed_nm": r.distance_sailed_nm,
                "rhumb_distance_nm": r.rhumb_distance_nm,
                "distance_ratio": r.distance_ratio,
                "avg_sog_kts": r.avg_sog_kts,
                "p90_sog_kts": r.p90_sog_kts,
                "max_sog_kts": r.max_sog_kts,
                "target_speed_kts": r.target_speed_kts,
                "pct_above_target": r.pct_above_target,
                "avg_abs_heel_deg": r.avg_abs_heel_deg,
                "p90_abs_heel_deg": r.p90_abs_heel_deg,
                "port_board_pct": r.port_board_pct,
                "stbd_board_pct": r.stbd_board_pct,
                "port_avg_sog_kts": r.port_avg_sog_kts,
                "stbd_avg_sog_kts": r.stbd_avg_sog_kts,
                "avg_trim_deg": r.avg_trim_deg,
                "median_abs_drift_deg": r.median_abs_drift_deg,
                "max_abs_drift_deg": r.max_abs_drift_deg,
                "tacks_count": r.tacks_count,
                "gybes_count": r.gybes_count,
                "avg_tack_speed_loss_kts": r.avg_tack_speed_loss_kts,
                "avg_tack_recovery_sec": r.avg_tack_recovery_sec,
                "start_metrics": r.start_metrics.model_dump() if r.start_metrics else None,
                "mark_roundings": [m.model_dump() for m in r.mark_roundings],
                "legs": [leg.model_dump() for leg in r.legs],
                "notable_maneuvers": [
                    m.model_dump() for m in r.maneuvers[:12]
                ],
                "notes": r.notes,
            }
        )

    return {
        "available": True,
        "source_system": briefing.source_system,
        "boat_name": briefing.boat_name,
        "race_date": briefing.race_date,
        "timezone": briefing.timezone,
        "source_files": briefing.source_files,
        "sidecar_used": briefing.sidecar_used,
        "recording_window": f"{briefing.recording_start} to {briefing.recording_end}",
        "recording_duration_min": briefing.recording_duration_min,
        "total_distance_nm": briefing.total_distance_nm,
        "active_racing_min": briefing.active_racing_min,
        "racing_distance_nm": briefing.racing_distance_nm,
        "overall_avg_sog_kts": briefing.overall_avg_sog_kts,
        "overall_max_sog_kts": briefing.overall_max_sog_kts,
        "total_maneuvers": briefing.total_maneuvers,
        "avg_tack_speed_loss_kts": briefing.avg_tack_speed_loss_kts,
        "peak_abs_drift_deg": briefing.peak_abs_drift_deg,
        "dock_breaks": [b.model_dump() for b in briefing.dock_breaks],
        "races": races_out,
        "warnings": briefing.warnings,
    }


def load_race_telemetry_for_briefing(
    regatta_dir: Path,
    phase: BriefingPhase,
    *,
    boat_name: str | None = None,
    target_date: str | None = None,
    timezone_name: str = "America/New_York",
    first_warning_time: str | None = None,
    prior_races_completed: int | None = None,
    explicit_file: Path | None = None,
) -> tuple[RaceTelemetryBriefing | None, list[tuple[ParsedTelemetryTrack, list[tuple[int, int, TelemetryRaceSummary]]]], list[str]]:
    """Deterministically discover, parse, and analyze boat telemetry for `end_of_day` briefings.

    Enforces strict per-boat privacy isolation and phase gating:
    - Returns `(None, [], [])` for non-`end_of_day` phases or when `boat_name` is unset.
    """
    if phase != "end_of_day" or not (boat_name or "").strip():
        return None, [], []

    csv_files, warnings = discover_telemetry_files(
        regatta_dir,
        boat_name=boat_name.strip(),
        target_date=target_date,
        timezone_name=timezone_name,
        explicit_file=explicit_file,
    )
    if not csv_files:
        return None, [], warnings

    # Currently process the primary (or chronologically first) matching file for the day
    csv_path = csv_files[0]
    if len(csv_files) > 1:
        warnings.append(
            f"Multiple telemetry CSVs matched {target_date or 'date'} ({[p.name for p in csv_files]}); "
            f"using '{csv_path.name}'."
        )

    try:
        track = parse_vakaros_csv(csv_path, timezone_name=timezone_name)
    except Exception as exc:
        warnings.append(f"Failed to parse telemetry CSV '{csv_path.name}': {exc}")
        return None, [], warnings

    sidecar_path = find_sidecar_for_csv(csv_path)
    sidecar = load_sidecar_config(sidecar_path)
    sidecar_name = sidecar_path.name if sidecar_path else ""

    # Strict boat-ownership guard: if a sidecar explicitly names a different boat, refuse to load it
    sc_boat = str(sidecar.get("boat_name") or "").strip()
    if sc_boat and normalize_alnum(sc_boat) != normalize_alnum(boat_name):
        warnings.append(
            f"Telemetry file '{csv_path.name}' skipped: sidecar boat_name '{sc_boat}' does not match "
            f"target boat '{boat_name.strip()}'."
        )
        return None, [], warnings

    briefing, race_slices = analyze_vakaros_track(
        track,
        regatta_dir=regatta_dir,
        boat_name=boat_name.strip(),
        sidecar=sidecar,
        sidecar_filename=sidecar_name,
        first_warning_time=first_warning_time,
        prior_races_completed=prior_races_completed,
    )
    if warnings:
        briefing.warnings.extend(warnings)
    return briefing, [(track, race_slices)], list(briefing.warnings)
