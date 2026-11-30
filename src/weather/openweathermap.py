from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from src.agent.env import get_openweathermap_api_key, get_openweathermap_daily_limit
from src.models.briefing import WeatherAlert, WeatherBriefing, WeatherTimelineStep
from src.weather.base import (
    FORECAST_HORIZON_HOURS,
    WeatherFetchResult,
    WeatherProvider,
    WeatherTimelineResolution,
    c_to_f,
    degrees_to_cardinal,
    meters_to_nm,
    ms_to_knots,
    parse_race_window,
    safe_zoneinfo,
    summarize_timeline_metrics,
)

OWM_TIMELINE_15MIN_URL = "https://api.openweathermap.org/data/4.0/onecall/timeline/15min"
OWM_TIMELINE_1H_URL = "https://api.openweathermap.org/data/4.0/onecall/timeline/1h"
OWM_ALERT_DETAIL_URL = "https://api.openweathermap.org/data/4.0/onecall/alert/{alert_id}"
HTTP_TIMEOUT_SECONDS = 10.0
CACHE_TTL_SECONDS = 3600  # 1 hour
MAX_EXTRA_PAGES = 1  # Single 50-step call covers 12.5 hours; cap pagination strictly
USER_AGENT = "agent-sailing-coach/1.0 (weather-briefing)"

_APPID_QUERY_RE = re.compile(r"(appid=)[^&\s\"']+", re.IGNORECASE)


def sanitize_url(url: str) -> str:
    """Strip any appid query parameter from URLs before logging or saving to disk."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        filtered_query = [
            (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "appid"
        ]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(filtered_query), parts.fragment))
    except Exception:
        return _APPID_QUERY_RE.sub(r"\1REDACTED", url)


def redact_secrets(text: str, api_key: str | None = None) -> str:
    """Remove API keys or appid query params from error strings and warnings."""
    cleaned = _APPID_QUERY_RE.sub(r"\1REDACTED", text or "")
    if api_key:
        cleaned = cleaned.replace(api_key, "REDACTED")
    return cleaned


def sanitize_raw_page(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a deep-enough copy of an OWM timeline payload with appid stripped from pagination links."""
    sanitized = dict(payload)
    for link_key in ("next", "prev"):
        if isinstance(sanitized.get(link_key), str):
            sanitized[link_key] = sanitize_url(sanitized[link_key])
    return sanitized


def _utc_today_key(now_utc: datetime) -> str:
    return now_utc.astimezone(timezone.utc).strftime("%Y-%m-%d")


class DailyQuotaLedger:
    """Persistent UTC daily counter enforcing OpenWeatherMap's free-tier call budget."""

    def __init__(self, ledger_path: Path, daily_limit: int = 900) -> None:
        self.ledger_path = ledger_path
        self.daily_limit = max(1, daily_limit)

    def _load(self) -> dict[str, Any]:
        if not self.ledger_path.exists():
            return {}
        try:
            data = json.loads(self.ledger_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self, data: dict[str, Any]) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        # Keep only the most recent 14 UTC days to prevent unbounded growth
        if len(data) > 14:
            for old_key in sorted(data.keys())[:-14]:
                data.pop(old_key, None)
        self.ledger_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def used_today(self, now_utc: datetime) -> int:
        day_key = _utc_today_key(now_utc)
        entry = self._load().get(day_key, {})
        if isinstance(entry, dict):
            return int(entry.get("total_calls", 0))
        return 0

    def can_spend(self, now_utc: datetime, calls: int = 1) -> bool:
        return (self.used_today(now_utc) + calls) <= self.daily_limit

    def record_call(self, now_utc: datetime, endpoint: str) -> int:
        day_key = _utc_today_key(now_utc)
        data = self._load()
        entry = data.get(day_key)
        if not isinstance(entry, dict):
            entry = {"total_calls": 0, "timeline_calls": 0, "alert_calls": 0}
        entry["total_calls"] = int(entry.get("total_calls", 0)) + 1
        if endpoint == "timeline":
            entry["timeline_calls"] = int(entry.get("timeline_calls", 0)) + 1
        elif endpoint == "alert":
            entry["alert_calls"] = int(entry.get("alert_calls", 0)) + 1
        entry["updated_at"] = now_utc.astimezone(timezone.utc).isoformat()
        data[day_key] = entry
        self._save(data)
        return int(entry["total_calls"])


def _select_alert_description(raw_desc: Any) -> str:
    """Extract English alert description from One Call 4.0 description array (or fallback string)."""
    if isinstance(raw_desc, str):
        return raw_desc.strip()
    if isinstance(raw_desc, list):
        english_first: str | None = None
        fallback: str | None = None
        for item in raw_desc:
            if not isinstance(item, dict):
                continue
            text = str(item.get("description") or "").strip()
            if not text:
                continue
            if fallback is None:
                fallback = text
            lang = str(item.get("language") or "").lower()
            if lang.startswith("en"):
                english_first = text
                break
        return english_first or fallback or ""
    return ""


def parse_owm_alert(raw_alert: dict[str, Any], tz_name: str) -> WeatherAlert:
    """Normalize a One Call 4.0 alert detail JSON payload into WeatherAlert."""
    tz = safe_zoneinfo(tz_name)
    start_ts = raw_alert.get("start")
    end_ts = raw_alert.get("end")
    start_iso = (
        datetime.fromtimestamp(int(start_ts), tz=timezone.utc).astimezone(tz).isoformat()
        if start_ts is not None
        else ""
    )
    end_iso = (
        datetime.fromtimestamp(int(end_ts), tz=timezone.utc).astimezone(tz).isoformat()
        if end_ts is not None
        else ""
    )
    tags = [str(t) for t in (raw_alert.get("tags") or []) if str(t).strip()]
    return WeatherAlert(
        alert_id=str(raw_alert.get("id") or ""),
        event=str(raw_alert.get("event") or "Weather Alert"),
        sender_name=str(raw_alert.get("sender_name") or ""),
        start_time=start_iso,
        end_time=end_iso,
        description=_select_alert_description(raw_alert.get("description")),
        tags=tags,
    )


def parse_owm_timeline_step(raw_node: dict[str, Any], tz_name: str) -> WeatherTimelineStep:
    """Normalize a single One Call 4.0 15-minute data point (queried with units=metric)."""
    tz = safe_zoneinfo(tz_name)
    dt_utc = datetime.fromtimestamp(int(raw_node["dt"]), tz=timezone.utc)
    dt_local = dt_utc.astimezone(tz)
    tz_abbr = dt_local.tzname() or ""
    local_label = dt_local.strftime("%H:%M") + (f" {tz_abbr}" if tz_abbr else "")

    temp_c = round(float(raw_node.get("temp", 0.0)), 1)
    temp_f = c_to_f(temp_c)
    feels_like_raw = raw_node.get("feels_like")
    feels_like_f = c_to_f(float(feels_like_raw)) if feels_like_raw is not None else None

    wind_speed_kts = ms_to_knots(float(raw_node.get("wind_speed", 0.0)))
    wind_gust_raw = raw_node.get("wind_gust")
    wind_gust_kts = ms_to_knots(float(wind_gust_raw)) if wind_gust_raw is not None else None
    wind_deg = int(round(float(raw_node.get("wind_deg", 0)))) % 360
    wind_cardinal = degrees_to_cardinal(wind_deg)

    vis_raw = raw_node.get("visibility")
    visibility_m = int(vis_raw) if vis_raw is not None else None
    visibility_nm = meters_to_nm(visibility_m) if visibility_m is not None else None

    weather_list = raw_node.get("weather") or []
    first_w = weather_list[0] if weather_list and isinstance(weather_list[0], dict) else {}
    weather_main = str(first_w.get("main") or "")
    weather_description = str(first_w.get("description") or "")

    pop_raw = raw_node.get("pop")
    precip_prob_pct = int(round(float(pop_raw) * 100.0)) if pop_raw is not None else None

    rain_mm_h: float | None = None
    rain_obj = raw_node.get("rain")
    if isinstance(rain_obj, dict) and rain_obj.get("1h") is not None:
        rain_mm_h = round(float(rain_obj["1h"]), 2)
    elif isinstance(rain_obj, (int, float)):
        rain_mm_h = round(float(rain_obj), 2)

    pressure_raw = raw_node.get("pressure")
    humidity_raw = raw_node.get("humidity")
    clouds_raw = raw_node.get("clouds")

    alert_ids = [str(a) for a in (raw_node.get("alerts") or []) if str(a).strip()]

    return WeatherTimelineStep(
        timestamp=dt_local.isoformat(),
        local_time_label=local_label,
        wind_speed_kts=wind_speed_kts,
        wind_gust_kts=wind_gust_kts,
        wind_deg=wind_deg,
        wind_cardinal=wind_cardinal,
        temp_f=temp_f,
        temp_c=temp_c,
        feels_like_f=feels_like_f,
        visibility_nm=visibility_nm,
        visibility_m=visibility_m,
        weather_main=weather_main,
        weather_description=weather_description,
        precip_prob_pct=precip_prob_pct,
        rain_mm_h=rain_mm_h,
        pressure_hpa=int(round(float(pressure_raw))) if pressure_raw is not None else None,
        humidity_pct=int(round(float(humidity_raw))) if humidity_raw is not None else None,
        clouds_pct=int(round(float(clouds_raw))) if clouds_raw is not None else None,
        alert_ids=alert_ids,
    )


class OpenWeatherMapOneCall4Provider(WeatherProvider):
    """OpenWeatherMap One Call API 4.0 provider (15-minute timeline + modular alerts)."""

    provider_name = "openweathermap_onecall_4.0"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        daily_limit: int | None = None,
        cache_ttl_seconds: int = CACHE_TTL_SECONDS,
        dotenv_path: Path | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._explicit_api_key = api_key
        self._explicit_daily_limit = daily_limit
        self.cache_ttl_seconds = cache_ttl_seconds
        self.dotenv_path = dotenv_path
        self.http_client = http_client

    def _resolve_api_key(self) -> str | None:
        if self._explicit_api_key is not None:
            return self._explicit_api_key.strip() or None
        return get_openweathermap_api_key(dotenv_path=self.dotenv_path)

    def _resolve_daily_limit(self) -> int:
        if self._explicit_daily_limit is not None:
            return max(1, self._explicit_daily_limit)
        return get_openweathermap_daily_limit(dotenv_path=self.dotenv_path)

    @staticmethod
    def _weather_cache_path(
        regatta_dir: Path | None,
        target_date: str,
        resolution: WeatherTimelineResolution = "15min",
    ) -> Path | None:
        if regatta_dir is None:
            return None
        safe_date = re.sub(r"[^0-9\-]", "", target_date.strip()[:10]) or "unknown"
        suffix = "_1h" if resolution == "1h" else ""
        return regatta_dir / "weather" / f"owm_{safe_date}{suffix}.json"

    @staticmethod
    def _shared_root(regatta_dir: Path | None) -> Path | None:
        if regatta_dir is None:
            return None
        return regatta_dir.parent

    @staticmethod
    def _load_json_dict(path: Path | None) -> dict[str, Any]:
        if path is None or not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _save_json_dict(path: Path | None, payload: dict[str, Any]) -> None:
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _try_load_cached_forecast(
        self,
        cache_path: Path | None,
        *,
        latitude: float,
        longitude: float,
        window_start: datetime,
        window_end: datetime,
        now_utc: datetime,
        allow_stale: bool = False,
    ) -> tuple[WeatherBriefing | None, float | None]:
        """Load cached WeatherBriefing if present and (fresh <= 1 hour OR allow_stale=True)."""
        data = self._load_json_dict(cache_path)
        if not data or "normalized" not in data:
            return None, None
        try:
            fetched_at = datetime.fromisoformat(str(data["fetched_at"]))
            age_s = (now_utc - fetched_at.astimezone(timezone.utc)).total_seconds()
            if (not allow_stale) and age_s > self.cache_ttl_seconds:
                return None, age_s
            req_meta = data.get("request") or {}
            # Invalidate cache if coordinates moved significantly (> ~500m)
            cached_lat = req_meta.get("latitude")
            cached_lon = req_meta.get("longitude")
            if cached_lat is not None and cached_lon is not None:
                if abs(float(cached_lat) - latitude) > 0.005 or abs(float(cached_lon) - longitude) > 0.005:
                    return None, age_s
            briefing = WeatherBriefing.model_validate(data["normalized"])
            return briefing, age_s
        except Exception:
            return None, None

    def _http_get_json(
        self,
        url: str,
        params: dict[str, Any] | None,
        api_key: str,
    ) -> dict[str, Any]:
        headers = {"User-Agent": USER_AGENT}
        if self.http_client is not None:
            resp = self.http_client.get(url, params=params, headers=headers)
        else:
            with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True) as client:
                resp = client.get(url, params=params, headers=headers)
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            body_hint = ""
            try:
                err_json = exc.response.json()
                body_hint = str(err_json.get("message") or "")
            except Exception:
                body_hint = exc.response.text[:160]
            hint = f" ({redact_secrets(body_hint, api_key)})" if body_hint else ""
            if status in (401, 403):
                raise RuntimeError(
                    f"OpenWeatherMap HTTP {status}{hint}. Confirm OPENWEATHERMAP_API_KEY is valid "
                    "and subscribed to One Call API 4.0."
                ) from exc
            raise RuntimeError(f"OpenWeatherMap HTTP {status}{hint}.") from exc
        payload = resp.json()
        if not isinstance(payload, dict):
            raise RuntimeError("Unexpected non-object JSON payload from OpenWeatherMap.")
        return payload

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
        tz = safe_zoneinfo(timezone_name)
        now_local = (as_of or datetime.now(tz)).astimezone(tz)
        now_utc = now_local.astimezone(timezone.utc)
        window_start, window_end, _ = parse_race_window(
            target_date, timezone_name=timezone_name, first_warning_time=first_warning_time
        )
        timeline_url = OWM_TIMELINE_1H_URL if resolution == "1h" else OWM_TIMELINE_15MIN_URL
        res_label = "1-hour" if resolution == "1h" else "15-minute"

        cache_path = self._weather_cache_path(regatta_dir, target_date, resolution=resolution)
        shared_root = self._shared_root(regatta_dir)
        daily_limit = self._resolve_daily_limit()
        ledger = (
            DailyQuotaLedger(shared_root / ".owm_usage.json", daily_limit=daily_limit)
            if shared_root is not None
            else None
        )
        alerts_cache_path = (shared_root / ".owm_alerts_cache.json") if shared_root is not None else None
        used_before = ledger.used_today(now_utc) if ledger else None

        # 1. Check local cache first (reused automatically when <= 1 hour old unless --refresh)
        if not refresh:
            cached, age_s = self._try_load_cached_forecast(
                cache_path,
                latitude=latitude,
                longitude=longitude,
                window_start=window_start,
                window_end=window_end,
                now_utc=now_utc,
                allow_stale=False,
            )
            if cached is not None:
                if forecast_context:
                    cached.forecast_context = forecast_context
                if first_warning_time and not cached.first_warning_time:
                    cached.first_warning_time = first_warning_time
                age_min = int((age_s or 0) // 60)
                cached.availability_note = (
                    f"Loaded from local weather cache ({age_min} min old; <= 60 min TTL, 0 API calls)."
                )
                return WeatherFetchResult(
                    briefing=cached,
                    warnings=[],
                    cache_hit=True,
                    api_calls_made=0,
                    daily_calls_used=used_before,
                    daily_calls_limit=daily_limit,
                    cache_path=str(cache_path) if cache_path else "",
                )

        # 2. Pre-flight 48-hour horizon check (0 API calls if outside One Call 4.0 forecast window)
        horizon_utc = now_utc + timedelta(hours=FORECAST_HORIZON_HOURS)
        if window_end.astimezone(timezone.utc) < now_utc:
            note = (
                f"Race date {target_date} is in the past; skipped OpenWeatherMap {res_label} "
                "forecast fetch (0 API calls)."
            )
            return WeatherFetchResult(
                briefing=None,
                warnings=[note],
                cache_hit=False,
                api_calls_made=0,
                daily_calls_used=used_before,
                daily_calls_limit=daily_limit,
            )
        if window_start.astimezone(timezone.utc) > horizon_utc:
            note = (
                f"Race date {target_date} starts beyond OpenWeatherMap One Call 4.0's 48-hour "
                f"{res_label} forecast horizon; skipped API call (0 API calls). Re-run within 48 hours of racing."
            )
            return WeatherFetchResult(
                briefing=None,
                warnings=[note],
                cache_hit=False,
                api_calls_made=0,
                daily_calls_used=used_before,
                daily_calls_limit=daily_limit,
            )

        # 3. Resolve API key
        api_key = self._resolve_api_key()
        if not api_key:
            return WeatherFetchResult(
                briefing=None,
                warnings=[
                    "Weather briefing skipped: OPENWEATHERMAP_API_KEY is not configured. "
                    f"Add `export OPENWEATHERMAP_API_KEY=\"your-key\"` to .env to enable {res_label} weather forecasts."
                ],
                cache_hit=False,
                api_calls_made=0,
                daily_calls_used=used_before,
                daily_calls_limit=daily_limit,
            )

        # 4. Enforce daily free-tier call cap before making any outbound HTTP request
        if ledger and not ledger.can_spend(now_utc, 1):
            stale_cached, age_s = self._try_load_cached_forecast(
                cache_path,
                latitude=latitude,
                longitude=longitude,
                window_start=window_start,
                window_end=window_end,
                now_utc=now_utc,
                allow_stale=True,
            )
            warn_msg = (
                f"OpenWeatherMap daily call limit reached ({used_before}/{daily_limit} UTC calls used today). "
                "Skipped live fetch to protect free-tier quota."
            )
            if stale_cached is not None:
                stale_cached.availability_note = (
                    f"Using stale local cache ({int((age_s or 0) // 60)} min old) because daily API limit "
                    f"({used_before}/{daily_limit}) was reached."
                )
                return WeatherFetchResult(
                    briefing=stale_cached,
                    warnings=[warn_msg],
                    cache_hit=True,
                    api_calls_made=0,
                    daily_calls_used=used_before,
                    daily_calls_limit=daily_limit,
                    cache_path=str(cache_path) if cache_path else "",
                )
            return WeatherFetchResult(
                briefing=None,
                warnings=[warn_msg],
                cache_hit=False,
                api_calls_made=0,
                daily_calls_used=used_before,
                daily_calls_limit=daily_limit,
            )

        # 5. Query One Call 4.0 15-minute timeline (pass start = max(window_start, now))
        effective_start_utc = max(window_start.astimezone(timezone.utc), now_utc)
        start_unix = int(effective_start_utc.timestamp())
        end_unix = int(window_end.astimezone(timezone.utc).timestamp())

        raw_pages: list[dict[str, Any]] = []
        raw_nodes: list[dict[str, Any]] = []
        warnings: list[str] = []
        calls_made = 0

        try:
            params: dict[str, Any] = {
                "lat": round(latitude, 5),
                "lon": round(longitude, 5),
                "start": start_unix,
                "units": "metric",
                "appid": api_key,
            }
            page = self._http_get_json(timeline_url, params=params, api_key=api_key)
            calls_made += 1
            if ledger:
                ledger.record_call(now_utc, "timeline")
            raw_pages.append(sanitize_raw_page(page))
            raw_nodes.extend([n for n in (page.get("data") or []) if isinstance(n, dict)])

            # Follow `next` only if we haven't covered window_end yet (strictly capped at MAX_EXTRA_PAGES)
            extra_pages = 0
            next_url = page.get("next")
            while (
                isinstance(next_url, str)
                and next_url.strip()
                and extra_pages < MAX_EXTRA_PAGES
                and raw_nodes
                and int(raw_nodes[-1].get("dt", 0)) < end_unix
            ):
                if ledger and not ledger.can_spend(now_utc, 1):
                    warnings.append(
                        f"Stopped weather pagination early to stay under daily quota ({daily_limit} calls/day)."
                    )
                    break
                # Ensure appid is present on next_url without duplicating it
                next_params = None if "appid=" in next_url.lower() else {"appid": api_key}
                page = self._http_get_json(next_url, params=next_params, api_key=api_key)
                calls_made += 1
                extra_pages += 1
                if ledger:
                    ledger.record_call(now_utc, "timeline")
                raw_pages.append(sanitize_raw_page(page))
                new_nodes = [n for n in (page.get("data") or []) if isinstance(n, dict)]
                if not new_nodes:
                    break
                raw_nodes.extend(new_nodes)
                next_url = page.get("next")
        except Exception as exc:
            err_text = redact_secrets(str(exc), api_key)
            warnings.append(f"OpenWeatherMap {res_label} forecast request failed: {err_text}")
            return WeatherFetchResult(
                briefing=None,
                warnings=warnings,
                cache_hit=False,
                api_calls_made=calls_made,
                daily_calls_used=ledger.used_today(now_utc) if ledger else None,
                daily_calls_limit=daily_limit,
            )

        # Use API-reported IANA timezone if provided and valid, else venue timezone
        api_tz_name = str(raw_pages[0].get("timezone") or "").strip() if raw_pages else ""
        effective_tz_name = api_tz_name or timezone_name

        # Filter strictly to [window_start, window_end] and deduplicate by dt
        win_start_unix = int(window_start.astimezone(timezone.utc).timestamp())
        seen_dts: set[int] = set()
        filtered_nodes: list[dict[str, Any]] = []
        for node in raw_nodes:
            dt_val = node.get("dt")
            if dt_val is None:
                continue
            dt_int = int(dt_val)
            if dt_int in seen_dts:
                continue
            if win_start_unix <= dt_int <= end_unix:
                seen_dts.add(dt_int)
                filtered_nodes.append(node)

        filtered_nodes.sort(key=lambda n: int(n["dt"]))
        steps = [parse_owm_timeline_step(n, effective_tz_name) for n in filtered_nodes]

        # 6. Collect unique alert IDs and resolve via alert cache + /data/4.0/onecall/alert/{id}
        unique_alert_ids: list[str] = []
        for step in steps:
            for aid in step.alert_ids:
                if aid not in unique_alert_ids:
                    unique_alert_ids.append(aid)

        alerts_cache = self._load_json_dict(alerts_cache_path)
        alerts_cache_dirty = False
        raw_alerts_saved: dict[str, Any] = {}
        resolved_alerts: list[WeatherAlert] = []

        for aid in unique_alert_ids:
            cached_raw = alerts_cache.get(aid)
            if isinstance(cached_raw, dict):
                raw_alerts_saved[aid] = cached_raw
                resolved_alerts.append(parse_owm_alert(cached_raw, effective_tz_name))
                continue

            if ledger and not ledger.can_spend(now_utc, 1):
                warnings.append(
                    f"Weather alert `{aid}` detail lookup skipped because daily quota ({daily_limit}) was reached."
                )
                continue

            try:
                alert_url = OWM_ALERT_DETAIL_URL.format(alert_id=aid)
                raw_alert = self._http_get_json(alert_url, params={"appid": api_key}, api_key=api_key)
                calls_made += 1
                if ledger:
                    ledger.record_call(now_utc, "alert")
                raw_alerts_saved[aid] = raw_alert
                alerts_cache[aid] = raw_alert
                alerts_cache_dirty = True
                resolved_alerts.append(parse_owm_alert(raw_alert, effective_tz_name))
            except Exception as exc:
                warnings.append(
                    f"Could not fetch details for weather alert `{aid}`: {redact_secrets(str(exc), api_key)}"
                )

        if alerts_cache_dirty:
            self._save_json_dict(alerts_cache_path, alerts_cache)

        wind_range, dominant_dir, temp_range, min_vis = summarize_timeline_metrics(steps)
        availability_note = ""
        if not steps:
            availability_note = (
                f"OpenWeatherMap returned 0 {res_label} forecast points inside "
                f"{window_start.isoformat()} to {window_end.isoformat()}."
            )
            warnings.append(availability_note)

        briefing = WeatherBriefing(
            provider=self.provider_name,
            timeline_resolution=resolution,
            target_date=target_date,
            forecast_context=forecast_context or f"Race Day Weather Forecast ({target_date})",
            first_warning_time=first_warning_time,
            fetched_at=now_local.isoformat(),
            latitude=round(latitude, 6),
            longitude=round(longitude, 6),
            timezone=effective_tz_name,
            window_start=window_start.isoformat(),
            window_end=window_end.isoformat(),
            wind_range_kts=wind_range,
            dominant_wind_dir=dominant_dir,
            temp_range_f=temp_range,
            min_visibility_nm=min_vis,
            alerts=resolved_alerts,
            timeline=steps,
            availability_note=availability_note,
        )

        # 7. Persist sanitized raw + normalized JSON locally for <=1h cache reuse & offline testing
        if cache_path is not None and steps:
            cache_payload = {
                "provider": self.provider_name,
                "fetched_at": now_utc.isoformat(),
                "cache_ttl_seconds": self.cache_ttl_seconds,
                "request": {
                    "latitude": round(latitude, 6),
                    "longitude": round(longitude, 6),
                    "target_date": target_date,
                    "timezone": effective_tz_name,
                    "first_warning_time": first_warning_time,
                    "resolution": resolution,
                    "window_start": window_start.isoformat(),
                    "window_end": window_end.isoformat(),
                },
                "raw_timeline_pages": raw_pages,
                "raw_alerts": raw_alerts_saved,
                "normalized": briefing.model_dump(),
            }
            self._save_json_dict(cache_path, cache_payload)

        return WeatherFetchResult(
            briefing=briefing,
            warnings=warnings,
            cache_hit=False,
            api_calls_made=calls_made,
            daily_calls_used=ledger.used_today(now_utc) if ledger else None,
            daily_calls_limit=daily_limit,
            cache_path=str(cache_path) if cache_path else "",
        )
