"""Deterministic NOAA CO-OPS tide, tidal current, and live PORTS nowcast retrieval tool."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
import json
import math
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx

from src.models.briefing import (
    CourseAreaSpec,
    CurrentStationPredictions,
    CurrentTurnEvent,
    HourlyCurrentPoint,
    LiveCurrentObservation,
    ModeledCurrentFieldSummary,
    NOAAStationInfo,
    TidalCurrentBriefing,
    TideEvent,
)
def _safe_zoneinfo(tz_name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo((tz_name or "America/New_York").strip() or "America/New_York")
    except Exception:
        return ZoneInfo("America/New_York")

NOAA_STATIONS_API_URL = "https://api.tidesandcurrents.noaa.gov/mdapi/prod/webapi/stations.json"
NOAA_DATAGETTER_URL = "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter"
NOAA_APPLICATION = "agent_sailing_coach"
USER_AGENT = "agent-sailing-coach/1.0 (noaa-tides-tool)"

HTTP_TIMEOUT_SECONDS = 10.0
STATION_CACHE_TTL_SECONDS = 30 * 24 * 3600  # 30 days
LOCAL_CURRENT_MAX_DISTANCE_NM = 0.25  # Quarter nautical mile proximity threshold
LIVE_PORTS_MAX_DISTANCE_NM = 15.0
NEAREST_CURRENT_STATIONS_COUNT = 2
EARTH_MEAN_RADIUS_NM = 6371.0088 / 1.852  # ~3440.0695 nautical miles

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_STATION_CACHE_DIR = PROJECT_ROOT / ".cache" / "noaa_stations"


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance between two signed decimal lat/lon points in nautical miles."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return EARTH_MEAN_RADIUS_NM * c


def _safe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def _safe_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _normalize_race_date(race_date: str | None, tz: ZoneInfo, now_local: datetime) -> date:
    """Accept YYYY-MM-DD, YYYYMMDD, or None (defaults to today's local date)."""
    if not race_date or not str(race_date).strip():
        return now_local.date()
    cleaned = str(race_date).strip()
    if len(cleaned) == 8 and cleaned.isdigit():
        return date(int(cleaned[0:4]), int(cleaned[4:6]), int(cleaned[6:8]))
    return date.fromisoformat(cleaned[:10])


def _parse_hhmm(value: str, fallback: time) -> tuple[time, str]:
    cleaned = (value or "").strip()
    parts = cleaned.split(":")
    if len(parts) >= 2:
        try:
            hour = int(parts[0])
            minute = int(parts[1])
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return time(hour, minute), f"{hour:02d}:{minute:02d}"
        except ValueError:
            pass
    return fallback, f"{fallback.hour:02d}:{fallback.minute:02d}"


def _parse_noaa_local_timestamp(raw_ts: str, tz: ZoneInfo) -> datetime | None:
    """Parse NOAA lst_ldt timestamp ('YYYY-MM-DD HH:MM' or 'YYYY-MM-DD HH:MM:SS') as tz-aware datetime."""
    cleaned = (raw_ts or "").strip()
    if not cleaned:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            naive = datetime.strptime(cleaned, fmt)
            return naive.replace(tzinfo=tz)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(cleaned)
        return parsed.astimezone(tz) if parsed.tzinfo else parsed.replace(tzinfo=tz)
    except ValueError:
        return None


def _format_local_label(dt: datetime) -> str:
    tz_abbr = dt.tzname() or ""
    return f"{dt.strftime('%H:%M')} {tz_abbr}".strip()


def _in_window(dt: datetime, window_start_dt: datetime, window_end_dt: datetime) -> bool:
    return window_start_dt <= dt <= window_end_dt


def _load_station_catalog(
    station_type: Literal["tidepredictions", "currentpredictions", "currents"],
    *,
    cache_dir: Path,
    client: httpx.Client,
    now_local: datetime,
    refresh_cache: bool,
    warnings: list[str],
) -> list[dict[str, Any]]:
    """Load NOAA station metadata for `station_type`, using a 30-day local JSON cache."""
    cache_path = cache_dir / f"{station_type}.json"
    stale_stations: list[dict[str, Any]] | None = None

    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            cached_stations = cached.get("stations")
            fetched_at_raw = cached.get("fetched_at")
            if isinstance(cached_stations, list):
                stale_stations = cached_stations
                if not refresh_cache and isinstance(fetched_at_raw, str):
                    fetched_dt = datetime.fromisoformat(fetched_at_raw)
                    if fetched_dt.tzinfo is None:
                        fetched_dt = fetched_dt.replace(tzinfo=now_local.tzinfo)
                    age_s = (now_local - fetched_dt.astimezone(now_local.tzinfo)).total_seconds()
                    if 0 <= age_s <= STATION_CACHE_TTL_SECONDS:
                        return cached_stations
        except Exception:
            stale_stations = None

    try:
        resp = client.get(
            NOAA_STATIONS_API_URL,
            params={"type": station_type},
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        payload = resp.json()
        if isinstance(payload, dict) and "error" in payload:
            err_msg = _extract_noaa_error(payload)
            raise ValueError(f"NOAA stations API error for type={station_type}: {err_msg}")
        stations = payload.get("stations", []) if isinstance(payload, dict) else []
        if not isinstance(stations, list):
            raise ValueError(f"Unexpected NOAA stations payload for type={station_type}.")

        envelope = {
            "fetched_at": now_local.isoformat(),
            "station_type": station_type,
            "stations": stations,
        }
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(envelope), encoding="utf-8")
        return stations
    except Exception as exc:
        if stale_stations is not None:
            warnings.append(
                f"NOAA station metadata refresh failed for '{station_type}' ({exc}); "
                "using stale local cache."
            )
            return stale_stations
        warnings.append(f"Failed to fetch NOAA station metadata for '{station_type}': {exc}")
        return []


def _extract_noaa_error(payload: Any) -> str:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)
        if err:
            return str(err)
    return "Unknown NOAA API error"


def _rank_stations(
    raw_stations: list[dict[str, Any]],
    lat: float,
    lon: float,
    *,
    deduplicate_by_id: bool = False,
    default_type: str = "",
) -> list[NOAAStationInfo]:
    """Convert raw NOAA station records into NOAAStationInfo objects sorted by Haversine distance (nm)."""
    candidates: list[NOAAStationInfo] = []
    for raw in raw_stations:
        if not isinstance(raw, dict):
            continue
        station_id = str(raw.get("id") or "").strip()
        st_lat = _safe_float(raw.get("lat"))
        st_lon = _safe_float(raw.get("lng") if "lng" in raw else raw.get("lon"))
        if not station_id or st_lat is None or st_lon is None:
            continue
        if not (-90.0 <= st_lat <= 90.0 and -180.0 <= st_lon <= 180.0):
            continue

        dist = round(haversine_nm(lat, lon, st_lat, st_lon), 2)
        st_type = str(raw.get("type") or default_type).strip().upper()
        currbin = _safe_int(raw.get("currbin") if "currbin" in raw else raw.get("bin"))
        depth_ft = _safe_float(raw.get("depth"))

        candidates.append(
            NOAAStationInfo(
                station_id=station_id,
                name=str(raw.get("name") or "").strip(),
                station_type=st_type,
                state=str(raw.get("state") or "").strip(),
                latitude=round(st_lat, 6),
                longitude=round(st_lon, 6),
                distance_nm=dist,
                currbin=currbin,
                depth_ft=depth_ft,
            )
        )

    if deduplicate_by_id:
        # When NOAA lists multiple depth bins for the same current station ID, keep the shallowest / surface bin
        best_by_id: dict[str, NOAAStationInfo] = {}
        for st in candidates:
            key = st.station_id.lower()
            existing = best_by_id.get(key)
            if existing is None:
                best_by_id[key] = st
            else:
                st_rank = (
                    st.depth_ft if st.depth_ft is not None else 9999.0,
                    st.currbin if st.currbin is not None else 9999,
                )
                ex_rank = (
                    existing.depth_ft if existing.depth_ft is not None else 9999.0,
                    existing.currbin if existing.currbin is not None else 9999,
                )
                if st_rank < ex_rank:
                    best_by_id[key] = st
        candidates = list(best_by_id.values())

    candidates.sort(key=lambda s: (s.distance_nm, s.station_id))
    return candidates


def _query_datagetter(
    client: httpx.Client,
    params: dict[str, str],
) -> tuple[dict[str, Any] | None, str | None]:
    """Execute a NOAA CO-OPS datagetter request, handling HTTP errors, timeouts, and JSON error payloads."""
    query_params = {
        "units": "english",
        "time_zone": "lst_ldt",
        "format": "json",
        "application": NOAA_APPLICATION,
        **params,
    }
    try:
        resp = client.get(
            NOAA_DATAGETTER_URL,
            params=query_params,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        payload = resp.json()
    except httpx.TimeoutException:
        return None, f"NOAA API timeout ({HTTP_TIMEOUT_SECONDS:.0f}s) for station {params.get('station')} ({params.get('product')})."
    except httpx.HTTPStatusError as exc:
        return None, f"NOAA API HTTP {exc.response.status_code} for station {params.get('station')} ({params.get('product')})."
    except Exception as exc:
        return None, f"NOAA API request error for station {params.get('station')} ({params.get('product')}): {exc}"

    if not isinstance(payload, dict):
        return None, f"Unexpected non-object NOAA response for station {params.get('station')}."
    if "error" in payload:
        return None, f"NOAA API error for station {params.get('station')} ({params.get('product')}): {_extract_noaa_error(payload)}"
    return payload, None


def _fetch_tide_hilo(
    client: httpx.Client,
    station: NOAAStationInfo,
    yyyymmdd: str,
    tz: ZoneInfo,
    window_start_dt: datetime,
    window_end_dt: datetime,
    warnings: list[str],
) -> list[TideEvent]:
    payload, err = _query_datagetter(
        client,
        {
            "station": station.station_id,
            "product": "predictions",
            "datum": "MLLW",
            "interval": "hilo",
            "begin_date": yyyymmdd,
            "end_date": yyyymmdd,
        },
    )
    if err:
        warnings.append(err)
        return []

    raw_preds = (payload or {}).get("predictions") or []
    events: list[TideEvent] = []
    for row in raw_preds:
        if not isinstance(row, dict):
            continue
        dt = _parse_noaa_local_timestamp(str(row.get("t") or ""), tz)
        height = _safe_float(row.get("v"))
        ev_type = str(row.get("type") or "").strip().upper()
        if dt is None or height is None or ev_type not in ("H", "L"):
            continue
        events.append(
            TideEvent(
                timestamp=dt.isoformat(),
                local_time_label=_format_local_label(dt),
                event_type=ev_type,  # type: ignore[arg-type]
                height_ft=round(height, 2),
                in_race_window=_in_window(dt, window_start_dt, window_end_dt),
            )
        )
    return events


def _extract_cp_rows(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not payload:
        return []
    cp_container = payload.get("current_predictions")
    if isinstance(cp_container, dict) and isinstance(cp_container.get("cp"), list):
        return [r for r in cp_container["cp"] if isinstance(r, dict)]
    if isinstance(cp_container, list):
        return [r for r in cp_container if isinstance(r, dict)]
    return []


def _query_current_predictions(
    client: httpx.Client,
    station: NOAAStationInfo,
    yyyymmdd: str,
    interval: Literal["max_slack", "h"],
) -> tuple[dict[str, Any] | None, str | None]:
    params: dict[str, str] = {
        "station": station.station_id,
        "product": "currents_predictions",
        "interval": interval,
        "begin_date": yyyymmdd,
        "end_date": yyyymmdd,
    }
    if station.currbin is not None:
        params["bin"] = str(station.currbin)

    payload, err = _query_datagetter(client, params)
    # Some subordinate stations reject an explicit bin parameter; retry once without bin if NOAA flags bin
    if err and "bin" in params and "bin" in err.lower():
        fallback_params = {k: v for k, v in params.items() if k != "bin"}
        payload2, err2 = _query_datagetter(client, fallback_params)
        if err2 is None:
            return payload2, None
    return payload, err


def _fetch_current_station_predictions(
    client: httpx.Client,
    station: NOAAStationInfo,
    yyyymmdd: str,
    tz: ZoneInfo,
    window_start_dt: datetime,
    window_end_dt: datetime,
    local_threshold_nm: float = LOCAL_CURRENT_MAX_DISTANCE_NM,
) -> CurrentStationPredictions:
    st_warnings: list[str] = []

    # 1. Max/Slack predictions (supported for both Reference 'R' and Subordinate 'S')
    ms_payload, ms_err = _query_current_predictions(client, station, yyyymmdd, "max_slack")
    max_slack_events: list[CurrentTurnEvent] = []
    if ms_err:
        st_warnings.append(ms_err)
    else:
        for row in _extract_cp_rows(ms_payload):
            dt = _parse_noaa_local_timestamp(str(row.get("Time") or row.get("t") or ""), tz)
            if dt is None:
                continue
            raw_type = str(row.get("Type") or row.get("type") or "").strip().lower()
            raw_vel = _safe_float(row.get("Velocity_Major") if "Velocity_Major" in row else row.get("v"))
            vel_signed = round(raw_vel, 2) if raw_vel is not None else 0.0
            if raw_type in ("flood", "ebb", "slack"):
                ev_type: Literal["flood", "ebb", "slack"] = raw_type  # type: ignore[assignment]
            elif vel_signed > 0:
                ev_type = "flood"
            elif vel_signed < 0:
                ev_type = "ebb"
            else:
                ev_type = "slack"

            mean_flood = _safe_float(row.get("meanFloodDir"))
            mean_ebb = _safe_float(row.get("meanEbbDir"))
            explicit_dir = _safe_float(row.get("Direction") if "Direction" in row else row.get("d"))
            if ev_type == "slack":
                dir_deg = None
            elif explicit_dir is not None:
                dir_deg = round(explicit_dir % 360.0, 1)
            elif ev_type == "flood" and mean_flood is not None:
                dir_deg = round(mean_flood % 360.0, 1)
            elif ev_type == "ebb" and mean_ebb is not None:
                dir_deg = round(mean_ebb % 360.0, 1)
            else:
                dir_deg = None

            max_slack_events.append(
                CurrentTurnEvent(
                    timestamp=dt.isoformat(),
                    local_time_label=_format_local_label(dt),
                    event_type=ev_type,
                    velocity_kts=round(abs(vel_signed), 2),
                    signed_velocity_kts=vel_signed,
                    direction_deg=dir_deg,
                    mean_flood_dir_deg=round(mean_flood % 360.0, 1) if mean_flood is not None else None,
                    mean_ebb_dir_deg=round(mean_ebb % 360.0, 1) if mean_ebb is not None else None,
                    in_race_window=_in_window(dt, window_start_dt, window_end_dt),
                )
            )

    # 2. Hourly curve: ONLY for Reference ('R') stations. NEVER query interval=h on Subordinate ('S') stations!
    is_reference = station.station_type.upper() == "R"
    hourly_curve: list[HourlyCurrentPoint] = []
    hourly_race_window: list[HourlyCurrentPoint] = []

    if is_reference:
        hr_payload, hr_err = _query_current_predictions(client, station, yyyymmdd, "h")
        if hr_err:
            st_warnings.append(hr_err)
        else:
            for row in _extract_cp_rows(hr_payload):
                dt = _parse_noaa_local_timestamp(str(row.get("Time") or row.get("t") or ""), tz)
                raw_vel = _safe_float(row.get("Velocity_Major") if "Velocity_Major" in row else row.get("v"))
                if dt is None or raw_vel is None:
                    continue
                vel_signed = round(raw_vel, 2)
                if vel_signed > 0:
                    state: Literal["flood", "ebb", "slack"] = "flood"
                elif vel_signed < 0:
                    state = "ebb"
                else:
                    state = "slack"

                explicit_dir = _safe_float(row.get("Direction") if "Direction" in row else row.get("d"))
                mean_flood = _safe_float(row.get("meanFloodDir"))
                mean_ebb = _safe_float(row.get("meanEbbDir"))
                if state == "slack":
                    dir_deg = None
                elif explicit_dir is not None:
                    dir_deg = round(explicit_dir % 360.0, 1)
                elif state == "flood" and mean_flood is not None:
                    dir_deg = round(mean_flood % 360.0, 1)
                elif state == "ebb" and mean_ebb is not None:
                    dir_deg = round(mean_ebb % 360.0, 1)
                else:
                    dir_deg = None

                in_win = _in_window(dt, window_start_dt, window_end_dt)
                pt = HourlyCurrentPoint(
                    timestamp=dt.isoformat(),
                    local_time_label=_format_local_label(dt),
                    state=state,
                    velocity_kts=round(abs(vel_signed), 2),
                    signed_velocity_kts=vel_signed,
                    direction_deg=dir_deg,
                    in_race_window=in_win,
                )
                hourly_curve.append(pt)
                if in_win:
                    hourly_race_window.append(pt)

    is_local = station.distance_nm <= local_threshold_nm
    if is_local:
        proximity_note = (
            f"Local to course ({station.distance_nm:.2f} nm <= {local_threshold_nm:.2f} nm)"
        )
    else:
        proximity_note = (
            f"Distant regional reference ({station.distance_nm:.2f} nm > {local_threshold_nm:.2f} nm — "
            "summarize potential regional impact only)"
        )

    return CurrentStationPredictions(
        station=station,
        is_local_to_course=is_local,
        proximity_note=proximity_note,
        max_slack_events=max_slack_events,
        hourly_curve_supported=is_reference,
        hourly_curve=hourly_curve,
        hourly_race_window=hourly_race_window,
        warnings=st_warnings,
    )


def _fetch_live_ports_nowcast(
    client: httpx.Client,
    station: NOAAStationInfo,
    tz: ZoneInfo,
    warnings: list[str],
) -> LiveCurrentObservation | None:
    payload, err = _query_datagetter(
        client,
        {
            "station": station.station_id,
            "product": "currents",
            "date": "latest",
            "bin": "1",
        },
    )
    if err:
        warnings.append(f"Live PORTS nowcast unavailable for {station.station_id}: {err}")
        return None

    data_rows = (payload or {}).get("data") or []
    if not isinstance(data_rows, list) or not data_rows:
        warnings.append(f"Live PORTS station {station.station_id} returned no latest observation data.")
        return None

    latest = data_rows[-1]
    if not isinstance(latest, dict):
        return None
    dt = _parse_noaa_local_timestamp(str(latest.get("t") or ""), tz)
    speed = _safe_float(latest.get("s"))
    direction = _safe_float(latest.get("d"))
    bin_num = _safe_int(latest.get("b")) or 1
    if dt is None or speed is None:
        warnings.append(f"Live PORTS station {station.station_id} returned unparseable latest reading.")
        return None

    return LiveCurrentObservation(
        station=station,
        timestamp=dt.isoformat(),
        local_time_label=_format_local_label(dt),
        speed_kts=round(abs(speed), 2),
        direction_deg=round(direction % 360.0, 1) if direction is not None else None,
        bin_number=bin_num,
    )


def _build_cosine_tide_series_from_hilo(
    client: httpx.Client,
    station: NOAAStationInfo,
    begin_str: str,
    end_str: str,
    tz: ZoneInfo,
    race_midnight: datetime,
    warnings: list[str],
) -> Any:
    """Fallback for Subordinate ('S') tide stations: fetch 3-day High/Low extrema and cosine-interpolate at 6-min steps."""
    import numpy as np
    from src.tools.current_model import TideForcingSeries

    payload, err = _query_datagetter(
        client,
        {
            "station": station.station_id,
            "product": "predictions",
            "datum": "MLLW",
            "interval": "hilo",
            "units": "metric",
            "begin_date": begin_str,
            "end_date": end_str,
        },
    )
    if err:
        warnings.append(f"Subordinate hilo tide forcing unavailable for bathymetry model: {err}")
        return None

    preds = (payload or {}).get("predictions") or []
    extrema: list[tuple[float, float]] = []
    for row in preds:
        if not isinstance(row, dict):
            continue
        dt = _parse_noaa_local_timestamp(str(row.get("t") or ""), tz)
        v = _safe_float(row.get("v"))
        if dt is None or v is None:
            continue
        extrema.append(((dt - race_midnight).total_seconds() / 60.0, float(v)))

    if len(extrema) < 2:
        return None
    extrema.sort(key=lambda pair: pair[0])

    # Cosine interpolation between each consecutive High/Low pair on a 6-minute grid
    t_start = extrema[0][0]
    t_end = extrema[-1][0]
    mins = np.arange(math.ceil(t_start / 6.0) * 6.0, t_end + 1e-6, 6.0, dtype=np.float64)
    if mins.size < 10:
        return None

    levs = np.empty_like(mins)
    seg = 0
    n_ext = len(extrema)
    for idx, m_val in enumerate(mins):
        while seg < n_ext - 2 and m_val > extrema[seg + 1][0]:
            seg += 1
        ta, ha = extrema[seg]
        tb, hb = extrema[seg + 1]
        span = max(1e-6, tb - ta)
        f = max(0.0, min(1.0, (m_val - ta) / span))
        levs[idx] = 0.5 * (ha + hb) + 0.5 * (ha - hb) * math.cos(math.pi * f)

    series = TideForcingSeries(minutes=mins, levels_m=levs, max_rate_mps=0.0)
    max_r = 0.0
    for m in range(0, 1440, 6):
        max_r = max(max_r, abs(series.rate_at(float(m))))
    series.max_rate_mps = max_r
    return series


def _fetch_tide_6min_3day(
    client: httpx.Client,
    station: NOAAStationInfo,
    target_d: date,
    tz: ZoneInfo,
    race_midnight: datetime,
    warnings: list[str],
) -> Any:
    """Fetch 3-day (D-1..D+1) 6-minute metric NOAA tide predictions for centered rate forcing.

    For Subordinate ('S') tide stations (which do not support interval=6), automatically falls back
    to cosine-interpolated 3-day High/Low (interval=hilo) predictions.
    """
    import numpy as np
    from src.tools.current_model import TideForcingSeries

    begin_str = (target_d - timedelta(days=1)).strftime("%Y%m%d")
    end_str = (target_d + timedelta(days=1)).strftime("%Y%m%d")

    if station.station_type.upper() != "R":
        return _build_cosine_tide_series_from_hilo(
            client, station, begin_str, end_str, tz, race_midnight, warnings
        )

    payload, err = _query_datagetter(
        client,
        {
            "station": station.station_id,
            "product": "predictions",
            "datum": "MLLW",
            "interval": "6",
            "units": "metric",
            "begin_date": begin_str,
            "end_date": end_str,
        },
    )
    if err:
        # Fallback cleanly to cosine-interpolated hilo if interval=6 fails on this station
        fallback = _build_cosine_tide_series_from_hilo(
            client, station, begin_str, end_str, tz, race_midnight, warnings
        )
        if fallback is not None:
            return fallback
        warnings.append(f"6-minute tide forcing unavailable for bathymetry model: {err}")
        return None

    preds = (payload or {}).get("predictions") or []
    mins: list[float] = []
    levs: list[float] = []
    for row in preds:
        if not isinstance(row, dict):
            continue
        dt = _parse_noaa_local_timestamp(str(row.get("t") or ""), tz)
        v = _safe_float(row.get("v"))
        if dt is None or v is None:
            continue
        mins.append((dt - race_midnight).total_seconds() / 60.0)
        levs.append(v)

    if len(mins) < 10:
        return _build_cosine_tide_series_from_hilo(
            client, station, begin_str, end_str, tz, race_midnight, warnings
        )

    order = np.argsort(mins)
    m_arr = np.asarray(mins, dtype=np.float64)[order]
    l_arr = np.asarray(levs, dtype=np.float64)[order]
    series = TideForcingSeries(minutes=m_arr, levels_m=l_arr, max_rate_mps=0.0)
    max_r = 0.0
    for m in range(0, 1440, 6):
        max_r = max(max_r, abs(series.rate_at(float(m))))
    series.max_rate_mps = max_r
    return series


def _fetch_bay_current_3day(
    client: httpx.Client,
    station: NOAAStationInfo,
    target_d: date,
    tz: ZoneInfo,
    race_midnight: datetime,
    warnings: list[str],
) -> Any:
    """Fetch 3-day (D-1..D+1) max/slack NOAA current predictions for open-boundary blending."""
    from src.tools.current_model import BayCurrentForcingSeries

    begin_str = (target_d - timedelta(days=1)).strftime("%Y%m%d")
    end_str = (target_d + timedelta(days=1)).strftime("%Y%m%d")
    params: dict[str, str] = {
        "station": station.station_id,
        "product": "currents_predictions",
        "interval": "max_slack",
        "begin_date": begin_str,
        "end_date": end_str,
    }
    if station.currbin is not None:
        params["bin"] = str(station.currbin)

    payload, err = _query_datagetter(client, params)
    if err and "bin" in params and "bin" in err.lower():
        fallback = {k: v for k, v in params.items() if k != "bin"}
        payload, err = _query_datagetter(client, fallback)
    if err:
        warnings.append(f"3-day Bay current forcing unavailable for bathymetry model: {err}")
        return None

    rows = _extract_cp_rows(payload)
    events: list[tuple[float, float]] = []
    flood_dir: float | None = None
    ebb_dir: float | None = None
    for row in rows:
        dt = _parse_noaa_local_timestamp(str(row.get("Time") or row.get("t") or ""), tz)
        if dt is None:
            continue
        v = _safe_float(row.get("Velocity_Major") if "Velocity_Major" in row else row.get("v"))
        if v is None:
            v = 0.0
        if flood_dir is None:
            mf = _safe_float(row.get("meanFloodDir"))
            if mf is not None:
                flood_dir = mf % 360.0
        if ebb_dir is None:
            me = _safe_float(row.get("meanEbbDir"))
            if me is not None:
                ebb_dir = me % 360.0
        events.append(((dt - race_midnight).total_seconds() / 60.0, float(v)))

    if len(events) < 2:
        return None
    events.sort(key=lambda pair: pair[0])
    return BayCurrentForcingSeries(
        event_minutes=[p[0] for p in events],
        event_signed_kts=[p[1] for p in events],
        flood_dir_deg=flood_dir if flood_dir is not None else 0.0,
        ebb_dir_deg=ebb_dir if ebb_dir is not None else 180.0,
    )


def get_tidal_current_brief(
    lat: float,
    lon: float,
    race_date: str | None = None,
    window_start: str = "09:00",
    window_end: str = "16:30",
    *,
    timezone_name: str = "America/New_York",
    cache_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    refresh_cache: bool = False,
    as_of: datetime | None = None,
    local_current_threshold_nm: float = LOCAL_CURRENT_MAX_DISTANCE_NM,
    course_area: CourseAreaSpec | None = None,
    images_dir: Path | None = None,
    enable_bathymetry_model: bool = False,
    dem_cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Fetch deterministic NOAA CO-OPS tides, current predictions, and live PORTS nowcast.

    Returns a JSON-serializable dict validated by `TidalCurrentBriefing`.
    Gracefully handles NOAA API errors, network timeouts, and Subordinate vs. Reference
    station rules without raising into the agent loop.
    """
    tz = _safe_zoneinfo(timezone_name)
    now_local = (as_of.astimezone(tz) if as_of is not None else datetime.now(tz))
    warnings: list[str] = []

    try:
        q_lat = float(lat)
        q_lon = float(lon)
    except (TypeError, ValueError):
        return TidalCurrentBriefing(
            query_lat=0.0,
            query_lon=0.0,
            race_date=now_local.date().isoformat(),
            timezone=str(tz.key),
            window_start=now_local.isoformat(),
            window_end=now_local.isoformat(),
            window_start_hhmm="09:00",
            window_end_hhmm="16:30",
            fetched_at=now_local.isoformat(),
            warnings=[f"Invalid coordinates passed to get_tidal_current_brief: lat={lat!r}, lon={lon!r}"],
        ).model_dump()

    if not (-90.0 <= q_lat <= 90.0 and -180.0 <= q_lon <= 180.0):
        return TidalCurrentBriefing(
            query_lat=q_lat,
            query_lon=q_lon,
            race_date=now_local.date().isoformat(),
            timezone=str(tz.key),
            window_start=now_local.isoformat(),
            window_end=now_local.isoformat(),
            window_start_hhmm="09:00",
            window_end_hhmm="16:30",
            fetched_at=now_local.isoformat(),
            warnings=[f"Out-of-range coordinates: lat={q_lat}, lon={q_lon}."],
        ).model_dump()

    try:
        target_d = _normalize_race_date(race_date, tz, now_local)
    except Exception:
        warnings.append(f"Unparseable race_date '{race_date}'; defaulting to today ({now_local.date().isoformat()}).")
        target_d = now_local.date()

    start_t, start_hhmm = _parse_hhmm(window_start, time(9, 0))
    end_t, end_hhmm = _parse_hhmm(window_end, time(16, 30))
    window_start_dt = datetime.combine(target_d, start_t, tzinfo=tz)
    window_end_dt = datetime.combine(target_d, end_t, tzinfo=tz)
    if window_end_dt < window_start_dt:
        window_end_dt = window_end_dt + timedelta(days=1)

    yyyymmdd = target_d.strftime("%Y%m%d")
    eff_cache_dir = cache_dir or DEFAULT_STATION_CACHE_DIR

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True)
    try:
        # 1. Station discovery with 30-day local cache
        raw_tides = _load_station_catalog(
            "tidepredictions",
            cache_dir=eff_cache_dir,
            client=client,
            now_local=now_local,
            refresh_cache=refresh_cache,
            warnings=warnings,
        )
        raw_curr_preds = _load_station_catalog(
            "currentpredictions",
            cache_dir=eff_cache_dir,
            client=client,
            now_local=now_local,
            refresh_cache=refresh_cache,
            warnings=warnings,
        )
        raw_live_ports = _load_station_catalog(
            "currents",
            cache_dir=eff_cache_dir,
            client=client,
            now_local=now_local,
            refresh_cache=refresh_cache,
            warnings=warnings,
        )

        ranked_tides = _rank_stations(raw_tides, q_lat, q_lon, deduplicate_by_id=True)
        ranked_curr_preds = _rank_stations(raw_curr_preds, q_lat, q_lon, deduplicate_by_id=True)
        ranked_live_ports = _rank_stations(
            raw_live_ports, q_lat, q_lon, deduplicate_by_id=True, default_type="LIVE"
        )

        nearest_tide = ranked_tides[0] if ranked_tides else None
        nearest_currents = ranked_curr_preds[:NEAREST_CURRENT_STATIONS_COUNT]
        nearest_live = (
            ranked_live_ports[0]
            if ranked_live_ports and ranked_live_ports[0].distance_nm <= LIVE_PORTS_MAX_DISTANCE_NM
            else None
        )

        # 2. Fetch Tide Hi/Lo predictions
        tide_events: list[TideEvent] = []
        if nearest_tide is not None:
            tide_events = _fetch_tide_hilo(
                client, nearest_tide, yyyymmdd, tz, window_start_dt, window_end_dt, warnings
            )
        else:
            warnings.append("No NOAA tide prediction stations found.")

        # 3. Fetch Current Predictions (Max/Slack for both; Hourly ONLY for Reference 'R' stations)
        current_station_preds: list[CurrentStationPredictions] = []
        for curr_st in nearest_currents:
            st_pred = _fetch_current_station_predictions(
                client,
                curr_st,
                yyyymmdd,
                tz,
                window_start_dt,
                window_end_dt,
                local_threshold_nm=local_current_threshold_nm,
            )
            current_station_preds.append(st_pred)
            warnings.extend(st_pred.warnings)
        if not nearest_currents:
            warnings.append("No NOAA current prediction stations found.")

        nearest_curr_dist = (
            min(cs.station.distance_nm for cs in current_station_preds)
            if current_station_preds
            else None
        )
        has_local_curr = any(cs.is_local_to_course for cs in current_station_preds)

        # 3b. Optional 2D bathymetry spatial current model (enabled for boat-specific briefings)
        modeled_summary: ModeledCurrentFieldSummary | None = None
        if enable_bathymetry_model:
            try:
                from src.render.current_map_renderer import render_race_window_current_snapshots
                from src.tools.course_area import _compute_padded_bbox
                from src.tools.current_model import evaluate_race_window_currents

                eff_area = course_area
                if eff_area is None:
                    min_lo, min_la, max_lo, max_la = _compute_padded_bbox([], q_lat, q_lon)
                    eff_area = CourseAreaSpec(
                        area_name=f"Racing Area ({q_lat:.3f}, {q_lon:.3f})",
                        min_lat=min_la,
                        max_lat=max_la,
                        min_lon=min_lo,
                        max_lon=max_lo,
                        bbox_source="venue_fallback",
                    )

                race_midnight = datetime.combine(target_d, time(0, 0), tzinfo=tz)
                tide_forcing = (
                    _fetch_tide_6min_3day(client, nearest_tide, target_d, tz, race_midnight, warnings)
                    if nearest_tide is not None
                    else None
                )
                primary_bay_st = nearest_currents[0] if nearest_currents else None
                bay_forcing = (
                    _fetch_bay_current_3day(client, primary_bay_st, target_d, tz, race_midnight, warnings)
                    if primary_bay_st is not None
                    else None
                )

                if tide_forcing is not None or bay_forcing is not None:
                    eval_res = evaluate_race_window_currents(
                        eff_area,
                        race_date_midnight=race_midnight,
                        window_start_dt=window_start_dt,
                        window_end_dt=window_end_dt,
                        tide_series=tide_forcing,
                        bay_series=bay_forcing,
                        tide_station_id=nearest_tide.station_id if nearest_tide else "",
                        bay_station_id=primary_bay_st.station_id if primary_bay_st else "",
                        bay_station_lat_lon=(
                            (primary_bay_st.latitude, primary_bay_st.longitude)
                            if primary_bay_st is not None
                            else None
                        ),
                        cache_dir=dem_cache_dir,
                        http_client=client,
                        as_of=now_local,
                    )
                    if eval_res is not None:
                        if images_dir is not None:
                            try:
                                eval_res.summary.snapshot_images = render_race_window_current_snapshots(
                                    eval_res,
                                    eval_res.course_area or eff_area,
                                    target_d.isoformat(),
                                    images_dir,
                                )
                            except Exception as exc:
                                eval_res.summary.warnings.append(f"Current map snapshot rendering failed: {exc}")
                        modeled_summary = eval_res.summary
                        warnings.extend(modeled_summary.warnings)
                else:
                    warnings.append("Bathymetry current model skipped: neither 6-minute tides nor regional currents available.")
            except Exception as exc:
                warnings.append(f"Bathymetry current model failed; falling back to NOAA station mode: {exc}")
                modeled_summary = None

        tactical_weighting: Literal[
            "current_and_tide",
            "bathymetry_modeled_current",
            "tide_primary_current_summary",
        ]
        if has_local_curr:
            tactical_weighting = "current_and_tide"
        elif modeled_summary is not None:
            tactical_weighting = "bathymetry_modeled_current"
        else:
            tactical_weighting = "tide_primary_current_summary"

        # 4. Fetch Live PORTS Nowcast ONLY if within 15 nm AND race_date is today
        live_nowcast: LiveCurrentObservation | None = None
        is_today = target_d == now_local.date()
        if nearest_live is not None and is_today:
            live_nowcast = _fetch_live_ports_nowcast(client, nearest_live, tz, warnings)

        brief = TidalCurrentBriefing(
            query_lat=round(q_lat, 6),
            query_lon=round(q_lon, 6),
            race_date=target_d.isoformat(),
            timezone=str(tz.key),
            window_start=window_start_dt.isoformat(),
            window_end=window_end_dt.isoformat(),
            window_start_hhmm=start_hhmm,
            window_end_hhmm=end_hhmm,
            fetched_at=now_local.isoformat(),
            tide_station=nearest_tide,
            tide_events=tide_events,
            current_stations=current_station_preds,
            current_proximity_threshold_nm=local_current_threshold_nm,
            has_local_current_station=has_local_curr,
            nearest_current_distance_nm=nearest_curr_dist,
            tactical_weighting=tactical_weighting,
            modeled_currents=modeled_summary,
            live_nowcast=live_nowcast,
            tactical_analysis=None,
            warnings=warnings,
        )
        return brief.model_dump()
    finally:
        if owns_client:
            client.close()
