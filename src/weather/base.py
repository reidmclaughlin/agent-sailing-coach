from abc import ABC, abstractmethod
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
import re
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from src.briefing.scheduler import BriefingRequest
from src.models.briefing import (
    DailyAggregationDay,
    DailyWeatherBriefing,
    RaceDaySchedule,
    WeatherBriefing,
    WeatherTimelineStep,
)

WeatherTimelineResolution = Literal["15min", "1h"]

MS_TO_KNOTS = 1.9438444924406
METERS_PER_NAUTICAL_MILE = 1852.0
DEFAULT_HOURS_BEFORE_WARNING = 2
DEFAULT_HOURS_AFTER_WARNING = 5
FALLBACK_START_HOUR = 8
FALLBACK_END_HOUR = 18
FORECAST_HORIZON_HOURS = 48
END_OF_DAY_LOOKAHEAD_HOURS = 48
DAILY_WEATHER_HORIZON_DAYS = 540  # ~1.5 years supported by One Call API 4.0 timeline/1day

_COMPASS_16 = (
    "N",
    "NNE",
    "NE",
    "ENE",
    "E",
    "ESE",
    "SE",
    "SSE",
    "S",
    "SSW",
    "SW",
    "WSW",
    "W",
    "WNW",
    "NW",
    "NNW",
)

_TIME_RE = re.compile(
    r"(?<!\d)(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[AaPp][Mm])?(?!\d)"
)


def ms_to_knots(speed_ms: float) -> float:
    """Convert meters/second to knots rounded to 1 decimal place."""
    return round(float(speed_ms) * MS_TO_KNOTS, 1)


def c_to_f(temp_c: float) -> float:
    """Convert Celsius to Fahrenheit rounded to 1 decimal place."""
    return round(float(temp_c) * 9.0 / 5.0 + 32.0, 1)


def kelvin_to_c(temp_k: float) -> float:
    """Convert Kelvin to Celsius rounded to 1 decimal place."""
    return round(float(temp_k) - 273.15, 1)


def kelvin_to_f(temp_k: float) -> float:
    """Convert Kelvin to Fahrenheit rounded to 1 decimal place."""
    return c_to_f(float(temp_k) - 273.15)


def kelvin_delta_to_f(delta_k: float) -> float:
    """Convert a Kelvin/Celsius temperature delta (e.g., standard deviation) to Fahrenheit delta."""
    return round(float(delta_k) * 9.0 / 5.0, 1)


def mm_to_inches(mm: float) -> float:
    """Convert millimeters to inches rounded to 2 decimal places."""
    return round(float(mm) / 25.4, 2)


def meters_to_nm(meters: float) -> float:
    """Convert meters to nautical miles rounded to 1 decimal place."""
    return round(float(meters) / METERS_PER_NAUTICAL_MILE, 1)


def degrees_to_cardinal(degrees: float) -> str:
    """Convert meteorological wind direction (0-360 deg) to 16-point compass cardinal."""
    normalized = float(degrees) % 360.0
    idx = int((normalized + 11.25) // 22.5) % 16
    return _COMPASS_16[idx]


def safe_zoneinfo(timezone_name: str | None) -> ZoneInfo:
    """Return a ZoneInfo instance, falling back to America/New_York if invalid."""
    tz_str = (timezone_name or "").strip() or "America/New_York"
    try:
        return ZoneInfo(tz_str)
    except Exception:
        return ZoneInfo("America/New_York")


def parse_local_warning_time(
    target_date_str: str,
    first_warning_time: str | None,
    tz: ZoneInfo,
) -> datetime | None:
    """Parse first_warning_time (e.g. '12:00 EST', '11:30 AM', or ISO datetime) on target_date."""
    try:
        target_d = date.fromisoformat(target_date_str.strip()[:10])
    except Exception:
        return None

    if not first_warning_time or not first_warning_time.strip():
        return None

    cleaned = first_warning_time.strip()
    if "T" in cleaned:
        try:
            dt = datetime.fromisoformat(cleaned)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=tz)
            return dt.astimezone(tz)
        except Exception:
            pass

    match = _TIME_RE.search(cleaned)
    if not match:
        return None
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or "0")
    ampm = (match.group("ampm") or "").lower()
    if ampm == "pm" and 1 <= hour <= 11:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return datetime.combine(target_d, time(hour, minute), tzinfo=tz)


def parse_race_window(
    target_date_str: str,
    timezone_name: str = "America/New_York",
    first_warning_time: str | None = None,
    hours_before: int = DEFAULT_HOURS_BEFORE_WARNING,
    hours_after: int = DEFAULT_HOURS_AFTER_WARNING,
) -> tuple[datetime, datetime, datetime | None]:
    """Compute timezone-aware (window_start, window_end, warning_dt) for a race day.

    When first_warning_time is known: [warning - 2h, warning + 5h] (clamped to target date).
    When unknown: [08:00, 18:00] local time on target_date.
    """
    tz = safe_zoneinfo(timezone_name)
    target_d = date.fromisoformat(target_date_str.strip()[:10])
    warning_dt = parse_local_warning_time(target_date_str, first_warning_time, tz)

    if warning_dt is not None:
        raw_start = warning_dt - timedelta(hours=hours_before)
        raw_end = warning_dt + timedelta(hours=hours_after)
        # Round start down and end up to clean 15-minute boundaries
        start_min = (raw_start.minute // 15) * 15
        window_start = raw_start.replace(minute=start_min, second=0, microsecond=0)
        end_rem = raw_end.minute % 15
        if end_rem:
            raw_end = raw_end + timedelta(minutes=(15 - end_rem))
        window_end = raw_end.replace(second=0, microsecond=0)
        return window_start, window_end, warning_dt

    window_start = datetime.combine(target_d, time(FALLBACK_START_HOUR, 0), tzinfo=tz)
    window_end = datetime.combine(target_d, time(FALLBACK_END_HOUR, 0), tzinfo=tz)
    return window_start, window_end, None


class WeatherTargetWindow(BaseModel):
    """Resolved eligibility and race window for fetching weather on a briefing request."""

    eligible: bool = False
    target_date: str | None = None
    day_number: int | None = None
    first_warning_time: str | None = None
    timeline_resolution: WeatherTimelineResolution = "15min"
    forecast_context: str = ""
    skip_reason: str = ""


def resolve_weather_target(
    request: BriefingRequest,
    race_days: list[RaceDaySchedule],
    timezone_name: str = "America/New_York",
    as_of: datetime | None = None,
) -> WeatherTargetWindow:
    """Determine which race day (if any) should receive a weather forecast for this briefing.

    Rules:
    - pre_day: target race day (eligible if race window overlaps [as_of, as_of + 48h]).
    - pre_regatta: Day 1 (eligible only if Day 1 starts within 48h of as_of).
    - end_of_day: next scheduled race day (day_number + 1) ONLY if its first warning
      (or 12:00 local fallback) is within 24 hours of as_of.
    """
    tz = safe_zoneinfo(timezone_name)
    now = (as_of or datetime.now(tz)).astimezone(tz)

    ordered = sorted(
        [rd for rd in race_days if rd.date],
        key=lambda r: (r.date, r.day_number),
    )

    def _find_day(day_num: int | None, date_str: str | None) -> RaceDaySchedule | None:
        if day_num is not None:
            for rd in ordered:
                if rd.day_number == day_num:
                    return rd
        if date_str:
            for rd in ordered:
                if rd.date == date_str:
                    return rd
        return None

    if request.phase == "pre_day":
        matched = _find_day(request.day_number, request.target_date)
        t_date = request.target_date or (matched.date if matched else None)
        t_warn = matched.first_warning_time if matched else None
        t_day = request.day_number or (matched.day_number if matched else None)
        if not t_date:
            return WeatherTargetWindow(
                eligible=False,
                skip_reason="No target race date resolved for pre_day weather forecast.",
            )
        w_start, w_end, _ = parse_race_window(t_date, timezone_name, t_warn)
        horizon = now + timedelta(hours=FORECAST_HORIZON_HOURS)
        if w_end < now:
            return WeatherTargetWindow(
                eligible=False,
                target_date=t_date,
                day_number=t_day,
                first_warning_time=t_warn,
                skip_reason=(
                    f"Target race day {t_date} is in the past relative to {now.isoformat()}; "
                    "skipping live 15-minute forecast (0 API calls)."
                ),
            )
        if w_start > horizon:
            return WeatherTargetWindow(
                eligible=False,
                target_date=t_date,
                day_number=t_day,
                first_warning_time=t_warn,
                skip_reason=(
                    f"Target race day {t_date} is beyond OpenWeatherMap's 48-hour 15-minute "
                    "forecast horizon (0 API calls). Re-run within 48 hours of racing for high-res weather."
                ),
            )
        label = f"Race Day {t_day} Forecast ({t_date})" if t_day else f"Race Day Forecast ({t_date})"
        return WeatherTargetWindow(
            eligible=True,
            target_date=t_date,
            day_number=t_day,
            first_warning_time=t_warn,
            forecast_context=label,
        )

    if request.phase == "pre_regatta":
        day1 = ordered[0] if ordered else None
        t_date = (day1.date if day1 else None) or request.target_date
        t_warn = day1.first_warning_time if day1 else None
        if not t_date:
            return WeatherTargetWindow(
                eligible=False,
                skip_reason="No Day 1 race date resolved yet for pre_regatta weather check.",
            )
        w_start, w_end, _ = parse_race_window(t_date, timezone_name, t_warn)
        horizon = now + timedelta(hours=FORECAST_HORIZON_HOURS)
        if w_end < now or w_start > horizon:
            return WeatherTargetWindow(
                eligible=False,
                target_date=t_date,
                day_number=1,
                first_warning_time=t_warn,
                skip_reason=(
                    f"Day 1 ({t_date}) is outside OpenWeatherMap's 48-hour 15-minute forecast "
                    "horizon; skipping weather fetch (0 API calls)."
                ),
            )
        return WeatherTargetWindow(
            eligible=True,
            target_date=t_date,
            day_number=1,
            first_warning_time=t_warn,
            forecast_context=f"Day 1 Pre-Regatta Weather Forecast ({t_date})",
        )

    # end_of_day: check if the next scheduled race day falls within the 48-hour 1h timeline horizon
    next_rd: RaceDaySchedule | None = None
    if request.day_number is not None:
        for rd in ordered:
            if rd.day_number > request.day_number:
                next_rd = rd
                break
    elif request.target_date:
        for rd in ordered:
            if rd.date > request.target_date:
                next_rd = rd
                break

    if next_rd is None:
        return WeatherTargetWindow(
            eligible=False,
            timeline_resolution="1h",
            skip_reason="No upcoming race day after this end-of-day briefing (0 API calls).",
        )

    w_start, w_end, warning_dt = parse_race_window(
        next_rd.date, timezone_name, next_rd.first_warning_time
    )
    anchor_dt = warning_dt or datetime.combine(
        date.fromisoformat(next_rd.date[:10]), time(12, 0), tzinfo=tz
    )
    hours_until_next = (anchor_dt - now).total_seconds() / 3600.0
    horizon = now + timedelta(hours=END_OF_DAY_LOOKAHEAD_HOURS)
    if w_end >= now and w_start <= horizon:
        return WeatherTargetWindow(
            eligible=True,
            target_date=next_rd.date,
            day_number=next_rd.day_number,
            first_warning_time=next_rd.first_warning_time,
            timeline_resolution="1h",
            forecast_context=f"Next-Day Weather Lookahead · Day {next_rd.day_number} ({next_rd.date})",
        )

    return WeatherTargetWindow(
        eligible=False,
        target_date=next_rd.date,
        day_number=next_rd.day_number,
        first_warning_time=next_rd.first_warning_time,
        timeline_resolution="1h",
        skip_reason=(
            f"Next scheduled race (Day {next_rd.day_number}, {next_rd.date}) is outside "
            f"OpenWeatherMap's {END_OF_DAY_LOOKAHEAD_HOURS}-hour 1h forecast horizon "
            f"({hours_until_next:.1f}h away); skipping end-of-day weather lookahead (0 API calls)."
        ),
    )


def summarize_timeline_metrics(
    steps: list[WeatherTimelineStep],
) -> tuple[str, str, str, float | None]:
    """Compute deterministic (wind_range_kts, dominant_wind_dir, temp_range_f, min_visibility_nm)."""
    if not steps:
        return "", "", "", None

    speeds = [s.wind_speed_kts for s in steps]
    gusts = [s.wind_gust_kts for s in steps if s.wind_gust_kts is not None]
    min_s, max_s = min(speeds), max(speeds)
    wind_range = f"{min_s:.1f}–{max_s:.1f} kt" if min_s != max_s else f"{min_s:.1f} kt"
    if gusts and max(gusts) > max_s:
        wind_range += f" (gusts to {max(gusts):.1f} kt)"

    cardinal_counts = Counter(s.wind_cardinal for s in steps if s.wind_cardinal)
    top_cardinal = cardinal_counts.most_common(1)[0][0] if cardinal_counts else ""
    degs = [s.wind_deg for s in steps]
    min_d, max_d = min(degs), max(degs)
    if min_d == max_d:
        dominant_dir = f"{top_cardinal} ({min_d:03d}°)".strip()
    else:
        dominant_dir = f"{top_cardinal} ({min_d:03d}°–{max_d:03d}°)".strip()

    temps = [s.temp_f for s in steps]
    min_t, max_t = min(temps), max(temps)
    temp_range = f"{min_t:.0f}°F–{max_t:.0f}°F" if round(min_t) != round(max_t) else f"{min_t:.0f}°F"

    vis_vals = [s.visibility_nm for s in steps if s.visibility_nm is not None]
    min_vis = min(vis_vals) if vis_vals else None

    return wind_range, dominant_dir, temp_range, min_vis


def summarize_daily_weather(
    days: list[DailyAggregationDay],
) -> tuple[str, str, str]:
    """Compute deterministic (temp_summary_f, wind_summary_kts, precip_summary) across regatta days."""
    if not days:
        return "", "", ""

    # Temperature summary
    lows = [d.temp_min_f for d in days if d.temp_min_f is not None]
    highs = [d.temp_max_f for d in days if d.temp_max_f is not None]
    day_temps = [d.temp_day_f for d in days if d.temp_day_f is not None]

    temp_summary = ""
    if lows and highs:
        lo_t, hi_t = min(lows), max(highs)
        temp_summary = f"{lo_t:.0f}°F–{hi_t:.0f}°F" if round(lo_t) != round(hi_t) else f"{lo_t:.0f}°F"
        if day_temps:
            temp_summary += f" (day avg {sum(day_temps) / len(day_temps):.0f}°F)"
    elif day_temps:
        lo_d, hi_d = min(day_temps), max(day_temps)
        temp_summary = f"{lo_d:.0f}°F–{hi_d:.0f}°F" if round(lo_d) != round(hi_d) else f"{lo_d:.0f}°F"

    # Wind summary (knots)
    w_speeds = [d.wind_speed_kts for d in days if d.wind_speed_kts is not None]
    w_gusts = [d.wind_gust_kts for d in days if d.wind_gust_kts is not None]

    wind_summary = ""
    if w_speeds:
        min_w, max_w = min(w_speeds), max(w_speeds)
        wind_summary = f"{min_w:.1f}–{max_w:.1f} kt" if round(min_w, 1) != round(max_w, 1) else f"{min_w:.1f} kt"
        if w_gusts and max(w_gusts) > max_w:
            wind_summary += f" (gusts to {max(w_gusts):.1f} kt)"

    # Precipitation summary (mm & in)
    p_vals = [d.precip_mm for d in days]
    total_mm = round(sum(p_vals), 2)
    max_mm = max(p_vals) if p_vals else 0.0
    wet_days = sum(1 for v in p_vals if v > 0.0)

    if total_mm <= 0.0:
        precip_summary = "Dry (0.0 mm)"
    elif len(days) == 1:
        precip_summary = f"{total_mm:.1f} mm ({mm_to_inches(total_mm):.2f} in)"
    else:
        precip_summary = (
            f"{total_mm:.1f} mm ({mm_to_inches(total_mm):.2f} in) total "
            f"({wet_days}/{len(days)} wet day{'s' if wet_days != 1 else ''}, max {max_mm:.1f} mm)"
        )

    return temp_summary, wind_summary, precip_summary


class DailyWeatherFetchResult(BaseModel):
    """Structured output returned by a daily aggregation weather fetch."""

    briefing: DailyWeatherBriefing | None = None
    warnings: list[str] = Field(default_factory=list)
    cache_hits: int = 0
    api_calls_made: int = 0
    daily_calls_used: int | None = None
    daily_calls_limit: int | None = None
    cache_paths: list[str] = Field(default_factory=list)


class WeatherFetchResult(BaseModel):
    """Structured output returned by a WeatherProvider implementation."""

    briefing: WeatherBriefing | None = None
    warnings: list[str] = Field(default_factory=list)
    cache_hit: bool = False
    api_calls_made: int = 0
    daily_calls_used: int | None = None
    daily_calls_limit: int | None = None
    cache_path: str = ""


class WeatherProvider(ABC):
    """Extensible interface for marine/race weather data providers."""

    provider_name: str = "base"

    @abstractmethod
    def fetch_race_day_forecast(
        self,
        *,
        latitude: float,
        longitude: float,
        target_date: str,
        timezone_name: str = "America/New_York",
        first_warning_time: str | None = None,
        forecast_context: str = "",
        resolution: WeatherTimelineResolution = "15min",
        regatta_dir: Path | None = None,
        refresh: bool = False,
        as_of: datetime | None = None,
    ) -> WeatherFetchResult:
        """Fetch and normalize a race-day weather forecast with local caching."""

    def fetch_daily_regatta_weather(
        self,
        *,
        latitude: float,
        longitude: float,
        race_days: list[RaceDaySchedule],
        timezone_name: str = "America/New_York",
        regatta_dir: Path | None = None,
        refresh: bool = False,
        as_of: datetime | None = None,
    ) -> DailyWeatherFetchResult:
        """Optional hook for fetching daily aggregated weather for all scheduled regatta days."""
        return DailyWeatherFetchResult(
            briefing=None,
            warnings=[f"Weather provider '{self.provider_name}' does not support daily aggregation weather."],
        )
