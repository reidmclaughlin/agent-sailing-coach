from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from src.agent.briefing_agent import MorningBriefingAgent
from src.agent.env import get_openweathermap_api_key, get_openweathermap_daily_limit
from src.briefing.scheduler import BriefingRequest
from src.models.briefing import (
    EventPageMetadata,
    LogisticsChecklist,
    RaceDaySchedule,
    RegattaBriefing,
    RegattaBriefingSynthesis,
    RegattaSummary,
    ResultsExtractionResult,
    VenueLocation,
    WeatherBriefing,
    WeatherCommentaryDraft,
)
from src.models.regatta import EventDocument, RegattaExtractionResult, RegattaInput
from src.providers.base import RegattaProvider
from src.render.briefing_renderer import (
    build_wind_trend_chart_data,
    render_briefing_html,
    render_briefing_markdown,
    render_forecast_timeline_html,
    write_briefing_outputs,
)
from src.weather.base import (
    c_to_f,
    degrees_to_cardinal,
    meters_to_nm,
    mm_to_inches,
    ms_to_knots,
    parse_race_window,
    resolve_weather_target,
)
from src.weather.openweathermap import (
    DailyQuotaLedger,
    OpenWeatherMapOneCall4Provider,
    _cluster_dates_into_1day_windows,
    parse_owm_daily_node,
    redact_secrets,
    sanitize_url,
)
from src.weather.registry import get_weather_provider, list_weather_providers


def _sample_timeline_node(
    dt_unix: int,
    *,
    temp_c: float = 10.0,
    feels_like_c: float = 8.0,
    wind_ms: float = 6.0,
    gust_ms: float | None = 8.5,
    wind_deg: int = 315,
    visibility_m: int = 10000,
    pressure: int = 1018,
    humidity: int = 62,
    clouds: int = 25,
    pop: float = 0.1,
    weather_main: str = "Clouds",
    weather_desc: str = "scattered clouds",
    alerts: list[str] | None = None,
) -> dict:
    node = {
        "dt": dt_unix,
        "temp": temp_c,
        "feels_like": feels_like_c,
        "pressure": pressure,
        "humidity": humidity,
        "dew_point": 3.0,
        "uvi": 2.1,
        "clouds": clouds,
        "visibility": visibility_m,
        "wind_speed": wind_ms,
        "wind_deg": wind_deg,
        "pop": pop,
        "weather": [
            {
                "id": 802,
                "main": weather_main,
                "description": weather_desc,
                "icon": "03d",
            }
        ],
    }
    if gust_ms is not None:
        node["wind_gust"] = gust_ms
    if alerts:
        node["alerts"] = alerts
    return node


def test_unit_conversions_and_compass_directions():
    assert ms_to_knots(5.14444) == pytest.approx(10.0, abs=0.1)
    assert ms_to_knots(0.0) == 0.0
    assert c_to_f(0.0) == 32.0
    assert c_to_f(10.0) == 50.0
    assert meters_to_nm(10000) == pytest.approx(5.4, abs=0.1)
    assert meters_to_nm(1852) == 1.0

    assert degrees_to_cardinal(0) == "N"
    assert degrees_to_cardinal(360) == "N"
    assert degrees_to_cardinal(359) == "N"
    assert degrees_to_cardinal(45) == "NE"
    assert degrees_to_cardinal(90) == "E"
    assert degrees_to_cardinal(225) == "SW"
    assert degrees_to_cardinal(315) == "NW"
    assert degrees_to_cardinal(338) == "NNW"


def test_parse_race_window_explicit_and_fallback():
    start, end, warn = parse_race_window("2026-11-22", "America/New_York", "12:00 EST")
    assert warn is not None
    assert warn.isoformat() == "2026-11-22T12:00:00-05:00"
    assert start.isoformat() == "2026-11-22T10:00:00-05:00"
    assert end.isoformat() == "2026-11-22T17:00:00-05:00"

    # Fallback window when first warning is missing
    fb_start, fb_end, fb_warn = parse_race_window("2026-11-22", "America/New_York", None)
    assert fb_warn is None
    assert fb_start.isoformat() == "2026-11-22T08:00:00-05:00"
    assert fb_end.isoformat() == "2026-11-22T18:00:00-05:00"


def test_resolve_weather_target_phase_rules():
    tz = ZoneInfo("America/New_York")

    # 1. Weekly series: Saturday morning before Day 2 (Sun Nov 22)
    weekly_days = [
        RaceDaySchedule(day_number=1, date="2026-11-15", first_warning_time="12:00 EST"),
        RaceDaySchedule(day_number=2, date="2026-11-22", first_warning_time="12:00 EST"),
        RaceDaySchedule(day_number=3, date="2026-11-29", first_warning_time="12:00 EST"),
    ]
    sat_morning = datetime(2026, 11, 21, 9, 0, tzinfo=tz)

    # pre_day for Day 2 (~25h away) -> eligible
    t_pre2 = resolve_weather_target(
        BriefingRequest(phase="pre_day", target_date="2026-11-22", day_number=2),
        weekly_days,
        as_of=sat_morning,
    )
    assert t_pre2.eligible is True
    assert t_pre2.timeline_resolution == "15min"
    assert t_pre2.target_date == "2026-11-22"
    assert t_pre2.first_warning_time == "12:00 EST"

    # pre_day for Day 3 (8 days away) -> ineligible (0 API calls)
    t_pre3 = resolve_weather_target(
        BriefingRequest(phase="pre_day", target_date="2026-11-29", day_number=3),
        weekly_days,
        as_of=sat_morning,
    )
    assert t_pre3.eligible is False
    assert "48-hour" in t_pre3.skip_reason

    # end_of_day on Day 2 (Sun 18:00) -> Day 3 is 7 days away -> ineligible (> 48h)
    sun_evening = datetime(2026, 11, 22, 18, 0, tzinfo=tz)
    t_eod_weekly = resolve_weather_target(
        BriefingRequest(phase="end_of_day", target_date="2026-11-22", day_number=2),
        weekly_days,
        as_of=sun_evening,
    )
    assert t_eod_weekly.eligible is False
    assert t_eod_weekly.timeline_resolution == "1h"
    assert "48-hour" in t_eod_weekly.skip_reason

    # 2. Consecutive-day weekend regatta (Sat/Sun):
    weekend_days = [
        RaceDaySchedule(day_number=1, date="2026-05-16", first_warning_time="11:00 EDT"),
        RaceDaySchedule(day_number=2, date="2026-05-17", first_warning_time="11:00 EDT"),
    ]
    # pre_regatta 30h before Day 1 -> eligible
    fri_morning = datetime(2026, 5, 15, 8, 0, tzinfo=tz)
    t_prereg_near = resolve_weather_target(
        BriefingRequest(phase="pre_regatta", target_date="2026-05-16"),
        weekend_days,
        as_of=fri_morning,
    )
    assert t_prereg_near.eligible is True
    assert t_prereg_near.target_date == "2026-05-16"

    # pre_regatta 5 days before Day 1 -> ineligible
    mon_morning = datetime(2026, 5, 11, 8, 0, tzinfo=tz)
    t_prereg_far = resolve_weather_target(
        BriefingRequest(phase="pre_regatta", target_date="2026-05-16"),
        weekend_days,
        as_of=mon_morning,
    )
    assert t_prereg_far.eligible is False

    # end_of_day Saturday 17:30 -> Sunday 11:00 is 17.5h away (<= 48h) -> eligible with 1h timeline!
    sat_evening = datetime(2026, 5, 16, 17, 30, tzinfo=tz)
    t_eod_b2b = resolve_weather_target(
        BriefingRequest(phase="end_of_day", target_date="2026-05-16", day_number=1),
        weekend_days,
        as_of=sat_evening,
    )
    assert t_eod_b2b.eligible is True
    assert t_eod_b2b.timeline_resolution == "1h"
    assert t_eod_b2b.target_date == "2026-05-17"
    assert "Lookahead" in t_eod_b2b.forecast_context

    # end_of_day Sunday (final day) -> no next race -> ineligible
    sun_final = datetime(2026, 5, 17, 17, 30, tzinfo=tz)
    t_eod_final = resolve_weather_target(
        BriefingRequest(phase="end_of_day", target_date="2026-05-17", day_number=2),
        weekend_days,
        as_of=sun_final,
    )
    assert t_eod_final.eligible is False


def test_owm_onecall4_timeline_pagination_alerts_cache_and_secret_scrubbing(tmp_path: Path):
    tz = ZoneInfo("America/New_York")
    as_of = datetime(2026, 11, 21, 9, 0, tzinfo=tz)
    regatta_dir = tmp_path / "regattas" / "50577_test"
    secret_key = "SUPER_SECRET_OWM_KEY_999"

    # Build 2 pages of 15-min steps spanning 10:00..17:00 EST on 2026-11-22
    win_start = datetime(2026, 11, 22, 10, 0, tzinfo=tz)
    alert_id = "ALERT-SCA-001"
    page1_nodes = [
        _sample_timeline_node(
            int((win_start + timedelta(minutes=15 * i)).timestamp()),
            temp_c=8.0 + 0.5 * i,
            wind_ms=5.5 + 0.2 * i,
            gust_ms=8.0 + 0.3 * i,
            wind_deg=310 + i * 2,
            visibility_m=9260,  # ~5.0 nm
            alerts=[alert_id] if i in (2, 3) else [],
        )
        for i in range(4)  # 10:00..10:45
    ]
    page2_nodes = [
        _sample_timeline_node(
            int((win_start + timedelta(minutes=15 * (4 + i))).timestamp()),
            temp_c=11.0 + 0.5 * i,
            wind_ms=7.5,
            gust_ms=10.5,
            wind_deg=325,
            visibility_m=10000,
            alerts=[alert_id] if i == 0 else [],  # Duplicate alert ID across pages
        )
        for i in range(4)  # 11:00..11:45
    ]
    # Include an out-of-window node (18:00) that must be filtered out
    page2_nodes.append(
        _sample_timeline_node(
            int(datetime(2026, 11, 22, 18, 0, tzinfo=tz).timestamp()),
            temp_c=2.0,
            wind_ms=20.0,
        )
    )

    calls = {"timeline": 0, "alert": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "/onecall/timeline/15min" in url_str:
            calls["timeline"] += 1
            if "page=2" not in url_str:
                return httpx.Response(
                    200,
                    json={
                        "lat": 38.97396,
                        "lon": -76.48529,
                        "timezone": "America/New_York",
                        "timezone_offset": -18000,
                        "data": page1_nodes,
                        "next": (
                            "https://api.openweathermap.org/data/4.0/onecall/timeline/15min"
                            f"?lat=38.97396&lon=-76.48529&page=2&appid={secret_key}"
                        ),
                    },
                )
            return httpx.Response(
                200,
                json={
                    "lat": 38.97396,
                    "lon": -76.48529,
                    "timezone": "America/New_York",
                    "timezone_offset": -18000,
                    "data": page2_nodes,
                },
            )
        if f"/onecall/alert/{alert_id}" in url_str:
            calls["alert"] += 1
            return httpx.Response(
                200,
                json={
                    "id": alert_id,
                    "sender_name": "NWS Baltimore MD/Washington DC",
                    "event": "Small Craft Advisory",
                    "start": int(datetime(2026, 11, 22, 9, 0, tzinfo=tz).timestamp()),
                    "end": int(datetime(2026, 11, 22, 18, 0, tzinfo=tz).timestamp()),
                    "description": [
                        {"language": "fr-FR", "description": "Avis de coup de vent."},
                        {"language": "en-US", "description": "Northwest winds 15 to 20 kt with gusts to 25 kt."},
                    ],
                    "tags": ["Wind", "Marine"],
                },
            )
        return httpx.Response(404, json={"message": "not found"})

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        provider = OpenWeatherMapOneCall4Provider(
            api_key=secret_key,
            daily_limit=900,
            cache_ttl_seconds=3600,
            http_client=client,
        )

        # First fetch: 2 timeline pages + 1 deduplicated alert call = 3 API calls
        res1 = provider.fetch_race_day_forecast(
            latitude=38.97396,
            longitude=-76.48529,
            target_date="2026-11-22",
            timezone_name="America/New_York",
            first_warning_time="12:00 EST",
            regatta_dir=regatta_dir,
            refresh=False,
            as_of=as_of,
        )
        assert res1.cache_hit is False
        assert res1.api_calls_made == 3
        assert res1.daily_calls_used == 3
        assert calls == {"timeline": 2, "alert": 1}
        assert res1.briefing is not None
        assert len(res1.briefing.timeline) == 8  # 18:00 node excluded
        assert res1.briefing.timeline[0].timestamp == "2026-11-22T10:00:00-05:00"
        assert res1.briefing.timeline[0].wind_speed_kts == pytest.approx(10.7, abs=0.1)
        assert res1.briefing.timeline[0].wind_cardinal == "NW"
        assert res1.briefing.min_visibility_nm == pytest.approx(5.0, abs=0.1)
        assert len(res1.briefing.alerts) == 1
        assert res1.briefing.alerts[0].event == "Small Craft Advisory"
        assert "Northwest winds 15 to 20 kt" in res1.briefing.alerts[0].description
        assert res1.briefing.alerts[0].start_time == "2026-11-22T09:00:00-05:00"

        # Verify saved local cache file exists, stores sanitized raw + normalized, and has NO secret key!
        cache_file = regatta_dir / "weather" / "owm_2026-11-22.json"
        assert cache_file.exists()
        raw_text = cache_file.read_text(encoding="utf-8")
        assert secret_key not in raw_text
        assert "appid=" not in raw_text
        cache_json = json.loads(raw_text)
        assert len(cache_json["raw_timeline_pages"]) == 2
        assert alert_id in cache_json["raw_alerts"]
        assert len(cache_json["normalized"]["timeline"]) == 8

        # Second fetch 45 minutes later (<= 1 hour TTL): 0 API calls, cache hit!
        res2 = provider.fetch_race_day_forecast(
            latitude=38.97396,
            longitude=-76.48529,
            target_date="2026-11-22",
            timezone_name="America/New_York",
            first_warning_time="12:00 EST",
            regatta_dir=regatta_dir,
            refresh=False,
            as_of=as_of + timedelta(minutes=45),
        )
        assert res2.cache_hit is True
        assert res2.api_calls_made == 0
        assert calls == {"timeline": 2, "alert": 1}

        # Third fetch 65 minutes later (> 1 hour TTL): re-fetches timeline, but reuses cached alert!
        res3 = provider.fetch_race_day_forecast(
            latitude=38.97396,
            longitude=-76.48529,
            target_date="2026-11-22",
            timezone_name="America/New_York",
            first_warning_time="12:00 EST",
            regatta_dir=regatta_dir,
            refresh=False,
            as_of=as_of + timedelta(minutes=65),
        )
        assert res3.cache_hit is False
        assert res3.api_calls_made == 2  # Timeline only; alert hit .owm_alerts_cache.json!
        assert calls == {"timeline": 4, "alert": 1}
        assert res3.daily_calls_used == 5


def test_owm_daily_quota_cap_missing_key_401_and_horizon(tmp_path: Path):
    tz = ZoneInfo("America/New_York")
    as_of = datetime(2026, 11, 21, 9, 0, tzinfo=tz)
    regatta_dir = tmp_path / "regattas" / "50577_quota"

    http_hits = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        http_hits["count"] += 1
        return httpx.Response(401, json={"message": f"Invalid API key {request.url}"})

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        # 1. Missing API key -> 0 HTTP calls, helpful warning
        no_key_provider = OpenWeatherMapOneCall4Provider(
            api_key="",
            daily_limit=900,
            http_client=client,
        )
        r_missing = no_key_provider.fetch_race_day_forecast(
            latitude=38.97,
            longitude=-76.48,
            target_date="2026-11-22",
            first_warning_time="12:00 EST",
            regatta_dir=regatta_dir,
            as_of=as_of,
        )
        assert r_missing.briefing is None
        assert r_missing.api_calls_made == 0
        assert http_hits["count"] == 0
        assert any("OPENWEATHERMAP_API_KEY" in w for w in r_missing.warnings)

        # 2. >48h horizon pre-flight check -> 0 HTTP calls
        key_provider = OpenWeatherMapOneCall4Provider(
            api_key="SECRET_KEY_123",
            daily_limit=2,
            http_client=client,
        )
        r_far = key_provider.fetch_race_day_forecast(
            latitude=38.97,
            longitude=-76.48,
            target_date="2026-11-29",
            first_warning_time="12:00 EST",
            regatta_dir=regatta_dir,
            as_of=as_of,
        )
        assert r_far.briefing is None
        assert r_far.api_calls_made == 0
        assert http_hits["count"] == 0
        assert any("48-hour" in w for w in r_far.warnings)

        # 3. HTTP 401 -> surfaces One Call 4.0 hint and scrubs secret key
        r_401 = key_provider.fetch_race_day_forecast(
            latitude=38.97,
            longitude=-76.48,
            target_date="2026-11-22",
            first_warning_time="12:00 EST",
            regatta_dir=regatta_dir,
            as_of=as_of,
        )
        assert r_401.briefing is None
        assert http_hits["count"] == 1
        assert all("SECRET_KEY_123" not in w for w in r_401.warnings)
        assert any("One Call API 4.0" in w for w in r_401.warnings)

        # 4. Pre-fill daily quota ledger to limit=2 -> blocks outbound HTTP calls completely
        ledger = DailyQuotaLedger(regatta_dir.parent / ".owm_usage.json", daily_limit=2)
        ledger.record_call(as_of.astimezone(timezone.utc), "timeline")
        ledger.record_call(as_of.astimezone(timezone.utc), "timeline")
        assert ledger.can_spend(as_of.astimezone(timezone.utc), 1) is False

        r_cap = key_provider.fetch_race_day_forecast(
            latitude=38.97,
            longitude=-76.48,
            target_date="2026-11-22",
            first_warning_time="12:00 EST",
            regatta_dir=regatta_dir,
            as_of=as_of,
        )
        assert r_cap.briefing is None
        assert r_cap.api_calls_made == 0
        assert http_hits["count"] == 1  # No additional HTTP request made!
        assert any("daily call limit reached" in w for w in r_cap.warnings)


def test_env_helpers_and_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("OPENWEATHERMAP_API_KEY", raising=False)
    monkeypatch.delenv("OWM_API_KEY", raising=False)
    monkeypatch.delenv("OPENWEATHERMAP_DAILY_LIMIT", raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        'export OPENWEATHERMAP_API_KEY="my-owm-key"\nOPENWEATHERMAP_DAILY_LIMIT=850\n',
        encoding="utf-8",
    )
    assert get_openweathermap_api_key(dotenv_path=env_file) == "my-owm-key"
    assert get_openweathermap_daily_limit(dotenv_path=env_file) == 850

    assert "openweathermap" in list_weather_providers()
    assert get_weather_provider("openweathermap").provider_name == "openweathermap_onecall_4.0"
    assert "appid=" not in sanitize_url("https://api.openweathermap.org/data/4.0/onecall/timeline/15min?lat=38&appid=ABC123&lon=-76")
    assert "ABC123" not in redact_secrets("failed at ?appid=ABC123 with ABC123", "ABC123")


class _StubRegattaProvider(RegattaProvider):
    provider_name = "yachtscoring"

    def event_url(self, regatta: RegattaInput) -> str:
        return f"https://www.yachtscoring.com/emenu.cfm?eID={regatta.regatta_id}"

    def fetch_event_overview(self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False):
        return EventPageMetadata(
            provider="yachtscoring",
            regatta_id=regatta.regatta_id,
            event_url=self.event_url(regatta),
            page_title=regatta.name,
            raw_header_text="Annapolis Yacht Club, Annapolis, MD",
            scraped_at="2026-11-21T09:00:00-05:00",
        )

    def ensure_documents(self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False):
        md_dir = regatta_dir / "md"
        md_dir.mkdir(parents=True, exist_ok=True)
        si_path = md_dir / "Sailing_Instructions.md"
        si_path.write_text(
            "Venue: Annapolis Yacht Club (38° 58.42' N, 076° 28.87' W). First warning 12:00 EST.",
            encoding="utf-8",
        )
        return RegattaExtractionResult(
            regatta=regatta,
            event_url=self.event_url(regatta),
            documents=[
                EventDocument(
                    title="Sailing Instructions",
                    category="SI",
                    source_url="https://example.com/si.pdf",
                    md_path=si_path,
                )
            ],
        )

    def ensure_results(self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False):
        return ResultsExtractionResult(regatta_id=regatta.regatta_id, provider="yachtscoring")


class _StubGeminiModels:
    def __init__(self, expected_phase: str, weather_target_date: str | None) -> None:
        self.calls = 0
        self.expected_phase = expected_phase
        self.weather_target_date = weather_target_date

    def generate_content(self, model, contents, config):
        self.calls += 1
        if self.calls == 1:
            return SimpleNamespace(
                function_calls=[
                    SimpleNamespace(name="get_regatta_overview", args={}),
                    SimpleNamespace(name="get_event_documents", args={}),
                    SimpleNamespace(
                        name="resolve_venue_coordinates",
                        args={"venue_query": "Annapolis Yacht Club, Annapolis, MD"},
                    ),
                ],
                candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
                text="",
            )
        if self.calls == 2 and self.weather_target_date:
            return SimpleNamespace(
                function_calls=[
                    SimpleNamespace(
                        name="get_weather_forecast",
                        args={
                            "latitude": 38.973667,
                            "longitude": -76.481167,
                            "target_date": self.weather_target_date,
                            "timezone": "America/New_York",
                            "first_warning_time": "12:00 EST",
                        },
                    )
                ],
                candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
                text="",
            )
        if getattr(config, "response_schema", None) is RegattaBriefingSynthesis:
            brief = RegattaBriefingSynthesis(
                regatta_id="50577",
                regatta_name="AYC Frostbite Series 1",
                provider="yachtscoring",
                event_url="https://www.yachtscoring.com/emenu.cfm?eID=50577",
                phase=self.expected_phase,  # type: ignore[arg-type]
                generated_at="2026-11-21T09:00:00-05:00",
                target_date="2026-11-22",
                day_number=2,
                total_race_days=6,
                headline="Day 2 Morning Briefing",
                executive_summary="Two races scheduled starting at 12:00 EST.",
                regatta_summary=RegattaSummary(
                    regatta_name="AYC Frostbite Series 1",
                    start_date="2026-11-15",
                    end_date="2026-12-20",
                    race_days=[
                        RaceDaySchedule(
                            day_number=2,
                            date="2026-11-22",
                            day_of_week="Sunday",
                            first_warning_time="12:00 EST",
                            scheduled_races=2,
                        )
                    ],
                    venue=VenueLocation(
                        venue_name="Annapolis Yacht Club",
                        racing_area="Severn River",
                        latitude=38.973667,
                        longitude=-76.481167,
                        coordinate_source="document",
                        timezone="America/New_York",
                    ),
                ),
                weather_commentary=WeatherCommentaryDraft(
                    headline_summary="Fresh NW breeze 12-16 kt with gusts to 20 kt; dress warm for 48F temps.",
                    tactical_notes=[
                        "Right shift trend from 310 to 325 deg through midday favors the right side early.",
                        "Small Craft Advisory active — inspect reefing/heavy-air jib setup before dock-out.",
                    ],
                )
                if self.weather_target_date
                else None,
                next_day_logistics=LogisticsChecklist(vhf_channels=["VHF Ch 71"]),
                action_items=["Check heavy-air jib and foul-weather gear", "Monitor VHF 71 at 11:30"],
            )
            return SimpleNamespace(parsed=brief, text=brief.model_dump_json())

        return SimpleNamespace(function_calls=[], candidates=[], text="Research complete.")


def test_agent_and_renderer_end_to_end_with_mocked_owm_weather(tmp_path: Path):
    tz = ZoneInfo("America/New_York")
    as_of = datetime(2026, 11, 21, 9, 0, tzinfo=tz)
    regatta = RegattaInput(regatta_id="50577", name="AYC Frostbite Series 1", boat_class="J/105")
    regatta_dir = tmp_path / "regattas" / regatta.slug

    win_start = datetime(2026, 11, 22, 11, 45, tzinfo=tz)
    nodes = [
        _sample_timeline_node(
            int((win_start + timedelta(minutes=15 * i)).timestamp()),
            temp_c=9.0,
            wind_ms=6.5 + 0.5 * i,
            gust_ms=9.5 + 0.5 * i,
            wind_deg=315 + 5 * i,
            alerts=["SCA-1"],
        )
        for i in range(3)  # 11:45, 12:00, 12:15
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if "/timeline/15min" in str(request.url):
            return httpx.Response(200, json={"timezone": "America/New_York", "data": nodes})
        if "/alert/SCA-1" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "id": "SCA-1",
                    "sender_name": "NWS",
                    "event": "Small Craft Advisory",
                    "start": int(datetime(2026, 11, 22, 10, 0, tzinfo=tz).timestamp()),
                    "end": int(datetime(2026, 11, 22, 17, 0, tzinfo=tz).timestamp()),
                    "description": [{"language": "en-US", "description": "Gusty NW winds to 22 kt."}],
                    "tags": ["Wind"],
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        owm_provider = OpenWeatherMapOneCall4Provider(
            api_key="test-key",
            daily_limit=900,
            http_client=http_client,
        )
        fake_client = SimpleNamespace(models=_StubGeminiModels("pre_day", "2026-11-22"))
        agent = MorningBriefingAgent(client=fake_client, weather_provider=owm_provider)

        race_days = [
            RaceDaySchedule(day_number=1, date="2026-11-15", first_warning_time="12:00 EST", scheduled_races=2),
            RaceDaySchedule(day_number=2, date="2026-11-22", first_warning_time="12:00 EST", scheduled_races=2),
        ]
        briefing = agent.generate_briefing(
            regatta=regatta,
            provider=_StubRegattaProvider(),
            regatta_dir=regatta_dir,
            request=BriefingRequest(phase="pre_day", target_date="2026-11-22", day_number=2, total_race_days=2),
            race_days=race_days,
            as_of=as_of,
        )

    assert briefing.weather_briefing is not None
    assert "Fresh NW breeze" in briefing.weather_briefing.headline_summary
    assert len(briefing.weather_briefing.tactical_notes) == 2
    assert len(briefing.weather_briefing.timeline) == 3
    assert len(briefing.weather_briefing.alerts) == 1
    assert briefing.weather_briefing.alerts[0].event == "Small Craft Advisory"

    md = render_briefing_markdown(briefing)
    assert "## Race Day 2 Forecast (2026-11-22)" in md
    assert "Small Craft Advisory" in md
    assert "15-Minute Forecast Timeline" in md
    assert "12:00 EST" in md

    stem = "day_02_2026-11-22_pre_day"
    paths = write_briefing_outputs(briefing, regatta_dir / "briefings", stem=stem)
    assert "forecast_timeline_html" in paths
    assert paths["forecast_timeline_html"].name == f"{stem}_forecast_timeline.html"
    assert paths["forecast_timeline_html"].exists()

    html = paths["html"].read_text(encoding="utf-8")
    assert "Active Weather Alerts (1)" in html
    assert html.index('class="page-tabs"') < html.index("<h2>Race Day Summary</h2>") < html.index("Active Weather Alerts (1)") < html.index('class="stats-grid"')
    assert "Small Craft Advisory" in html
    assert "Fresh NW breeze" in html
    assert "15-Minute Forecast Timeline" in html
    assert f"{stem}_forecast_timeline.html?from={stem}.html" in html
    assert '<table class="weather-table">' not in html

    ft_html = paths["forecast_timeline_html"].read_text(encoding="utf-8")
    assert 'id="forecast-timeline"' in ft_html
    assert 'id="wind-trend-chart"' in ft_html
    assert '<svg class="wind-chart-svg"' in ft_html
    assert ft_html.index('id="wind-trend-chart"') < ft_html.index('<table class="weather-table">')
    assert "15-Minute Forecast Timeline (America/New_York)" in ft_html
    assert "1st Warning" in ft_html
    assert "wind-arrow" in ft_html
    assert "12:00 EST" in ft_html
    assert "Small Craft Advisory" in ft_html
    assert f'href="{stem}.html"' in ft_html

    hub_html = paths["hub"].read_text(encoding="utf-8")
    assert f"{stem}_forecast_timeline.html?from={stem}.html" in hub_html


def test_end_of_day_next_day_weather_lookahead_uses_1h_timeline(tmp_path: Path):
    tz = ZoneInfo("America/New_York")
    # Saturday evening after Day 1 -> Sunday Day 2 starts at 11:00 EDT (~17.5h away)
    as_of = datetime(2026, 5, 16, 17, 30, tzinfo=tz)
    regatta = RegattaInput(regatta_id="50577", name="Spring Weekend Regatta", boat_class="J/105")
    regatta_dir = tmp_path / "regattas" / regatta.slug

    # Build hourly nodes across Sunday 10:00..15:00 EDT (first warning 12:00 -> window 10:00..17:00)
    win_start = datetime(2026, 5, 17, 10, 0, tzinfo=tz)
    nodes = [
        _sample_timeline_node(
            int((win_start + timedelta(hours=i)).timestamp()),
            temp_c=16.0 + 0.5 * i,
            feels_like_c=15.0 + 0.5 * i,
            wind_ms=5.0 + 0.4 * i,
            gust_ms=7.5 + 0.4 * i,
            wind_deg=180 + 5 * i,
            visibility_m=10000,
            pressure=1016 - i,
            pop=0.2,
            alerts=["SCA-2"] if i == 2 else [],
        )
        for i in range(6)  # 10:00..15:00 EDT
    ]
    endpoints_hit: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        endpoints_hit.append(url_str)
        if "/data/4.0/onecall/timeline/1h" in url_str:
            return httpx.Response(200, json={"timezone": "America/New_York", "data": nodes})
        if "/alert/SCA-2" in url_str:
            return httpx.Response(
                200,
                json={
                    "id": "SCA-2",
                    "sender_name": "NWS",
                    "event": "Small Craft Advisory",
                    "start": int(datetime(2026, 5, 17, 9, 0, tzinfo=tz).timestamp()),
                    "end": int(datetime(2026, 5, 17, 17, 0, tzinfo=tz).timestamp()),
                    "description": [{"language": "en-US", "description": "Southerly gusts to 20 kt."}],
                    "tags": ["Wind"],
                },
            )
        return httpx.Response(404)

    race_days = [
        RaceDaySchedule(day_number=1, date="2026-05-16", first_warning_time="11:00 EDT", scheduled_races=2),
        RaceDaySchedule(day_number=2, date="2026-05-17", first_warning_time="11:00 EDT", scheduled_races=2),
    ]

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        owm_provider = OpenWeatherMapOneCall4Provider(
            api_key="SECRET_1H_KEY",
            daily_limit=900,
            http_client=http_client,
        )
        fake_client = SimpleNamespace(models=_StubGeminiModels("end_of_day", "2026-05-17"))
        agent = MorningBriefingAgent(client=fake_client, weather_provider=owm_provider)
        briefing = agent.generate_briefing(
            regatta=regatta,
            provider=_StubRegattaProvider(),
            regatta_dir=regatta_dir,
            request=BriefingRequest(phase="end_of_day", target_date="2026-05-16", day_number=1, total_race_days=2),
            race_days=race_days,
            as_of=as_of,
        )
        briefing.next_day_preview = "Day 2 starts Sunday at 11:00 EDT."
        briefing.post_race_deadlines = ["Protest deadline: 18:00 EDT Saturday."]

    assert any("/data/4.0/onecall/timeline/1h" in u for u in endpoints_hit)
    assert not any("/timeline/15min" in u for u in endpoints_hit)

    # Separate 1h cache file saved with secrets scrubbed
    cache_1h = regatta_dir / "weather" / "owm_2026-05-17_1h.json"
    assert cache_1h.exists()
    assert "SECRET_1H_KEY" not in cache_1h.read_text(encoding="utf-8")

    assert briefing.weather_briefing is not None
    assert briefing.weather_briefing.timeline_resolution == "1h"
    assert len(briefing.weather_briefing.timeline) == 6
    assert len(briefing.weather_briefing.alerts) == 1
    assert any("1-hour timeline" in s for s in briefing.sources_used)

    md = render_briefing_markdown(briefing)
    assert "## Next-Day Weather Lookahead · Day 2 (2026-05-17)" in md
    assert "### 1-Hour Forecast Timeline" in md
    assert "### 15-Minute Forecast Timeline" not in md
    assert "| Local Time | Wind (kt) | Gust (kt) | Direction | Conditions | Precip % | Temp (°F) | Visibility (nm) | Pressure (hPa) |" in md
    assert md.index("## Next-Day Preview & Lookahead") < md.index(
        "## Next-Day Weather Lookahead · Day 2 (2026-05-17)"
    ) < md.index("## Post-Race Deadlines & Filing Windows")

    stem = "day_01_2026-05-16_end_of_day"
    html = render_briefing_html(briefing, stem=stem)
    assert "Next-Day Weather (2026-05-17)" in html
    assert "1-Hour Forecast" in html
    assert "1-Hour Forecast Timeline (America/New_York)" in html
    assert "15-Minute Forecast Timeline" not in html
    assert "Small Craft Advisory" in html
    assert f"{stem}_forecast_timeline.html?from={stem}.html" in html
    assert '<table class="weather-table">' not in html
    assert html.index("<h2>Next-Day Preview &amp; Lookahead</h2>") < html.index(
        'id="weather-briefing"'
    ) < html.index("<h3>Post-Race Deadlines &amp; Filing Windows</h3>")

    ft_html = render_forecast_timeline_html(briefing, default_back_href=f"{stem}.html")
    assert 'id="forecast-timeline"' in ft_html
    assert 'id="wind-trend-chart"' in ft_html
    assert ft_html.index('id="wind-trend-chart"') < ft_html.index('<table class="weather-table">')
    assert "1-Hour Forecast Timeline (America/New_York)" in ft_html
    assert "15-Minute Forecast Timeline" not in ft_html
    assert '<table class="weather-table">' in ft_html
    assert "wind-arrow" in ft_html
    assert "Small Craft Advisory" in ft_html


def test_wind_trend_chart_unwraps_north_wraparound_and_interpolates_first_warning():
    from src.models.briefing import WeatherTimelineStep

    wb = WeatherBriefing(
        target_date="2026-11-29",
        timezone="America/New_York",
        first_warning_time="12:05 EST",
        timeline=[
            WeatherTimelineStep(
                timestamp="2026-11-29T11:45:00-05:00",
                local_time_label="11:45 EST",
                wind_speed_kts=7.5,
                wind_gust_kts=11.0,
                wind_deg=350,
                wind_cardinal="N",
                temp_f=48.0,
                temp_c=8.9,
            ),
            WeatherTimelineStep(
                timestamp="2026-11-29T12:00:00-05:00",
                local_time_label="12:00 EST",
                wind_speed_kts=8.5,
                wind_gust_kts=12.5,
                wind_deg=358,
                wind_cardinal="N",
                temp_f=49.0,
                temp_c=9.4,
            ),
            WeatherTimelineStep(
                timestamp="2026-11-29T12:15:00-05:00",
                local_time_label="12:15 EST",
                wind_speed_kts=9.5,
                wind_gust_kts=14.0,
                wind_deg=5,
                wind_cardinal="N",
                temp_f=49.0,
                temp_c=9.4,
            ),
            WeatherTimelineStep(
                timestamp="2026-11-29T12:30:00-05:00",
                local_time_label="12:30 EST",
                wind_speed_kts=10.2,
                wind_gust_kts=15.1,
                wind_deg=12,
                wind_cardinal="NNE",
                temp_f=50.0,
                temp_c=10.0,
            ),
        ],
    )
    chart = build_wind_trend_chart_data(wb)
    assert chart is not None
    assert len(chart["points"]) == 4
    assert chart["has_gusts"] is True
    assert len(chart["gust_polylines"]) == 1
    assert len(chart["gust_band_polygons"]) == 1

    # Continuous veering across 350 -> 358 -> 005 -> 012 must move smoothly upward (decreasing SVG y)
    dir_ys = [pt["dir_y"] for pt in chart["points"]]
    assert dir_ys[0] > dir_ys[1] > dir_ys[2] > dir_ys[3], f"Expected smooth upward veer, got {dir_ys}"
    # Y-axis direction ticks should wrap modulo 360 cleanly (including 000° N)
    assert any(t["deg"] == 0 for t in chart["dir_ticks"])

    # First warning 12:05 EST should interpolate 1/3 between 12:00 (idx 1) and 12:15 (idx 2)
    fw = chart["first_warning"]
    assert fw is not None
    assert fw["label"] == "1st Warning (12:05)"
    x_1200 = chart["points"][1]["x"]
    x_1215 = chart["points"][2]["x"]
    assert fw["x"] == pytest.approx(x_1200 + (x_1215 - x_1200) / 3.0, abs=0.1)

    # Single-step edge case renders cleanly without division-by-zero
    wb_single = wb.model_copy(update={"timeline": [wb.timeline[0]]})
    single_chart = build_wind_trend_chart_data(wb_single)
    assert single_chart is not None
    assert len(single_chart["points"]) == 1
    assert single_chart["sustained_area"] == ""


def _sample_onecall4_daily_node(
    year: int,
    month: int,
    day: int,
    *,
    temp_day_c: float = 21.64,
    temp_min_c: float = 18.98,
    temp_max_c: float = 22.03,
    wind_ms: float = 8.81,
    wind_deg: int = 175,
    wind_gust_ms: float | None = None,
    rain_mm: float | None = 9.73,
    pop: float | None = None,
    weather_main: str = "Rain",
    weather_desc: str = "moderate rain",
) -> dict:
    dt_utc = int(datetime(year, month, day, 0, 0, tzinfo=timezone.utc).timestamp())
    node: dict = {
        "dt": dt_utc,
        "temp": {
            "day": temp_day_c,
            "min": temp_min_c,
            "max": temp_max_c,
            "night": temp_min_c,
            "eve": temp_day_c - 0.1,
            "morn": temp_min_c + 0.6,
        },
        "feels_like": {
            "day": temp_day_c,
            "night": temp_min_c,
            "eve": temp_day_c - 0.1,
            "morn": temp_min_c + 0.6,
        },
        "pressure": 1009.12,
        "humidity": 76,
        "dew_point": 17.43,
        "wind_speed": wind_ms,
        "wind_deg": wind_deg,
        "weather": [
            {
                "id": 501,
                "main": weather_main,
                "description": weather_desc,
                "icon": "10d",
            }
        ],
        "clouds": 58,
    }
    if wind_gust_ms is not None:
        node["wind_gust"] = wind_gust_ms
    if rain_mm is not None:
        node["rain"] = rain_mm
    if pop is not None:
        node["pop"] = pop
    return node


def test_owm_onecall4_daily_aggregation_batching_cache_quota_and_errors(tmp_path: Path):
    from datetime import date as _date

    assert mm_to_inches(25.4) == 1.0

    # Window clustering batches consecutive & <=10-day spans to minimize API calls
    weekend = _cluster_dates_into_1day_windows([_date(2027, 1, 9), _date(2027, 1, 10)])
    assert len(weekend) == 1
    weekly_6 = _cluster_dates_into_1day_windows(
        [
            _date(2026, 11, 15),
            _date(2026, 11, 22),
            _date(2026, 11, 29),
            _date(2026, 12, 6),
            _date(2026, 12, 13),
            _date(2026, 12, 20),
        ]
    )
    assert len(weekly_6) == 3  # 2 Sundays per <=10-day window

    # Parse single One Call 4.0 timeline/1day node (units=metric)
    parsed = parse_owm_daily_node(
        _sample_onecall4_daily_node(2027, 1, 9, wind_ms=8.81, wind_deg=175, wind_gust_ms=11.0, rain_mm=9.73),
        date_str="2027-01-09",
        day_number=1,
    )
    assert parsed.date == "2027-01-09"
    assert parsed.day_of_week == "Saturday"
    assert parsed.temp_day_c == pytest.approx(21.6, abs=0.1)
    assert parsed.temp_day_f == pytest.approx(70.9, abs=0.2)
    assert parsed.temp_min_f == pytest.approx(66.2, abs=0.2)
    assert parsed.temp_max_f == pytest.approx(71.6, abs=0.2)
    assert parsed.wind_speed_kts == pytest.approx(17.1, abs=0.1)
    assert parsed.wind_gust_kts == pytest.approx(21.4, abs=0.1)
    assert parsed.wind_deg == 175
    assert parsed.wind_cardinal == "S"
    assert parsed.precip_mm == pytest.approx(9.73, abs=0.01)
    assert parsed.precip_in == pytest.approx(0.38, abs=0.01)
    assert parsed.weather_description == "moderate rain"

    # Batched fetch for 2 consecutive regatta days -> 1 single API call + 24h per-date cache + ledger
    tz = ZoneInfo("America/New_York")
    as_of = datetime(2026, 12, 8, 16, 0, tzinfo=tz)
    regatta_dir = tmp_path / "regattas" / "2027-viper-winter-series-1"
    race_days = [
        RaceDaySchedule(day_number=1, date="2027-01-09", day_of_week="Saturday"),
        RaceDaySchedule(day_number=2, date="2027-01-10", day_of_week="Sunday"),
    ]
    seen_requests: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen_requests.append((request.url.path, params))
        assert request.url.host == "api.openweathermap.org"
        assert request.url.path == "/data/4.0/onecall/timeline/1day"
        assert params["units"] == "metric"
        assert params["cnt"] == "2"
        assert params["appid"] == "secret-oc4-key-999"
        return httpx.Response(
            200,
            json={
                "lat": 27.3366,
                "lon": -82.5309,
                "timezone": "America/New_York",
                "timezone_offset": -18000,
                "data": [
                    _sample_onecall4_daily_node(2027, 1, 9, wind_ms=8.81, wind_deg=175, rain_mm=9.73),
                    _sample_onecall4_daily_node(
                        2027, 1, 10, temp_day_c=20.52, temp_min_c=19.39, temp_max_c=20.79,
                        wind_ms=6.65, wind_deg=261, rain_mm=0.12, weather_desc="light rain",
                    ),
                ],
                "next": "https://api.openweathermap.org/data/4.0/onecall/timeline/1day?appid=secret-oc4-key-999",
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenWeatherMapOneCall4Provider(
            api_key="secret-oc4-key-999",
            daily_limit=900,
            http_client=client,
        )
        res1 = provider.fetch_daily_regatta_weather(
            latitude=27.336581,
            longitude=-82.530855,
            race_days=race_days,
            regatta_dir=regatta_dir,
            as_of=as_of,
        )
        assert res1.briefing is not None
        assert len(res1.briefing.days) == 2
        assert res1.api_calls_made == 1  # Both consecutive days fetched in ONE call!
        assert res1.cache_hits == 0
        assert res1.daily_calls_used == 1
        assert "12.9–17.1 kt" in res1.briefing.wind_summary_kts
        assert "66°F–72°F" in res1.briefing.temp_summary_f
        assert "9.8 mm" in res1.briefing.precip_summary or "9.9 mm" in res1.briefing.precip_summary
        assert len(seen_requests) == 1

        # Verify cache file exists and does NOT leak appid
        cfile = regatta_dir / "weather" / "owm_1day_2027-01-09.json"
        assert cfile.exists()
        assert "secret-oc4-key-999" not in cfile.read_text(encoding="utf-8")

        # Verify ledger recorded daily_calls
        ledger_data = json.loads((tmp_path / "regattas" / ".owm_usage.json").read_text(encoding="utf-8"))
        today_entry = next(iter(ledger_data.values()))
        assert today_entry["daily_calls"] == 1
        assert today_entry["total_calls"] == 1

        # Second call within 24h hits cache -> 0 API calls
        res2 = provider.fetch_daily_regatta_weather(
            latitude=27.336581,
            longitude=-82.530855,
            race_days=race_days,
            regatta_dir=regatta_dir,
            as_of=as_of + timedelta(hours=6),
        )
        assert res2.briefing is not None
        assert res2.api_calls_made == 0
        assert res2.cache_hits == 2
        assert len(seen_requests) == 1

    # 401 unauthorized stops early with clear One Call API 4.0 message & redacted key
    unauth_calls = {"count": 0}

    def unauth_handler(request: httpx.Request) -> httpx.Response:
        unauth_calls["count"] += 1
        return httpx.Response(401, json={"message": "Invalid API key bad-secret-key"})

    with httpx.Client(transport=httpx.MockTransport(unauth_handler)) as unauth_client:
        unauth_provider = OpenWeatherMapOneCall4Provider(
            api_key="bad-secret-key",
            http_client=unauth_client,
        )
        res_unauth = unauth_provider.fetch_daily_regatta_weather(
            latitude=27.336581,
            longitude=-82.530855,
            race_days=race_days,
            regatta_dir=tmp_path / "regattas_unauth" / "viper",
            as_of=as_of,
        )
        assert res_unauth.briefing is None
        assert unauth_calls["count"] == 1
        assert any("One Call API 4.0" in w for w in res_unauth.warnings)
        assert all("bad-secret-key" not in w for w in res_unauth.warnings)

    # Missing API key degrades gracefully with 0 calls
    no_key_provider = OpenWeatherMapOneCall4Provider(api_key="")
    res_nokey = no_key_provider.fetch_daily_regatta_weather(
        latitude=27.336581,
        longitude=-82.530855,
        race_days=race_days,
        regatta_dir=tmp_path / "regattas_nokey" / "viper",
        as_of=as_of,
    )
    assert res_nokey.briefing is None
    assert res_nokey.api_calls_made == 0
    assert any("OPENWEATHERMAP_API_KEY" in w for w in res_nokey.warnings)


def test_pre_regatta_only_daily_weather_agent_and_renderer(tmp_path: Path):
    tz = ZoneInfo("America/New_York")
    # 30 days before Day 1 -> outside 48h 15-min forecast horizon, eligible for pre_regatta daily aggregation
    as_of = datetime(2026, 12, 8, 16, 0, tzinfo=tz)
    regatta = RegattaInput(
        regatta_id="2027-viper-winter-series-1",
        name="2027 Viper Winter Series 1",
        provider="manual",
        boat_class="Viper",
    )
    regatta_dir = tmp_path / "regattas" / regatta.slug
    race_days = [
        RaceDaySchedule(day_number=1, date="2027-01-09", day_of_week="Saturday", first_warning_time="12:00 EST"),
        RaceDaySchedule(day_number=2, date="2027-01-10", day_of_week="Sunday", first_warning_time="10:00 EST"),
    ]

    # Stage 2 schema must remain strictly under 20,000 bytes
    assert len(json.dumps(RegattaBriefingSynthesis.model_json_schema())) < 20000

    daily_calls = {"count": 0}

    def daily_handler(request: httpx.Request) -> httpx.Response:
        if "/data/4.0/onecall/timeline/1day" in request.url.path:
            daily_calls["count"] += 1
            return httpx.Response(
                200,
                json={
                    "lat": 27.3366,
                    "lon": -82.5309,
                    "timezone": "America/New_York",
                    "timezone_offset": -18000,
                    "data": [
                        _sample_onecall4_daily_node(2027, 1, 9, wind_ms=8.81, wind_deg=175, rain_mm=9.73),
                        _sample_onecall4_daily_node(
                            2027, 1, 10, temp_day_c=20.52, temp_min_c=19.39, temp_max_c=20.79,
                            wind_ms=6.65, wind_deg=261, rain_mm=0.12, weather_desc="light rain",
                        ),
                    ],
                },
            )
        return httpx.Response(404)

    class _PreRegattaStubGeminiModels:
        def __init__(self, expected_phase: str) -> None:
            self.expected_phase = expected_phase
            self.stage1_calls = 0
            self.declared_tool_names: list[str] = []

        def generate_content(self, model, contents, config=None):
            schema = getattr(config, "response_schema", None)
            if schema is None:
                self.stage1_calls += 1
                if self.stage1_calls == 1:
                    tools = getattr(config, "tools", None) or []
                    for t in tools:
                        for fd in getattr(t, "function_declarations", None) or []:
                            self.declared_tool_names.append(fd.name)
                    fcalls = [
                        SimpleNamespace(name="get_regatta_overview", args={}),
                        SimpleNamespace(name="get_event_documents", args={}),
                        SimpleNamespace(name="resolve_venue_coordinates", args={"venue_query": "Sarasota, FL"}),
                    ]
                    if "get_daily_regatta_weather" in self.declared_tool_names:
                        fcalls.append(
                            SimpleNamespace(
                                name="get_daily_regatta_weather",
                                args={"latitude": 27.336581, "longitude": -82.530855},
                            )
                        )
                    return SimpleNamespace(function_calls=fcalls, candidates=[], text="")
                return SimpleNamespace(function_calls=[], candidates=[], text="Research complete.")

            draft = RegattaBriefingSynthesis(
                regatta_id=regatta.regatta_id,
                regatta_name=regatta.name,
                provider="manual",
                event_url="https://www.regattanetwork.com/event/31919",
                phase=self.expected_phase,  # type: ignore[arg-type]
                generated_at=as_of.isoformat(),
                target_date="2027-01-09",
                day_number=None if self.expected_phase == "pre_regatta" else 1,
                total_race_days=2,
                headline="2027 Viper Winter Series 1 Briefing",
                executive_summary="Two days of racing on Sarasota Bay.",
                regatta_summary=RegattaSummary(
                    regatta_name=regatta.name,
                    start_date="2027-01-09",
                    end_date="2027-01-10",
                    race_days=race_days,
                    venue=VenueLocation(
                        venue_name="Sarasota Sailing Squadron",
                        racing_area="Sarasota Bay",
                        latitude=27.336581,
                        longitude=-82.530855,
                        coordinate_source="geocoded",
                        timezone="America/New_York",
                    ),
                ),
                weather_commentary=WeatherCommentaryDraft(
                    headline_summary="Breezy 13–17 kt southerly-to-westerly shift with mild 66–72°F temps and Saturday rain.",
                    tactical_notes=[
                        "Pack foul-weather gear for Saturday's 9.7 mm moderate rain and 17 kt S breeze.",
                        "Expect breeze to clock right to W (261°) at ~13 kt on Sunday.",
                    ],
                )
                if self.expected_phase == "pre_regatta"
                else None,
                next_day_logistics=LogisticsChecklist(vhf_channels=["VHF Ch 72"]),
                action_items=["Pack foul-weather gear and medium-heavy air sails"],
            )
            return SimpleNamespace(parsed=draft, text=draft.model_dump_json())

    with httpx.Client(transport=httpx.MockTransport(daily_handler)) as http_client:
        owm_provider = OpenWeatherMapOneCall4Provider(
            api_key="test-oc4-key",
            http_client=http_client,
        )

        # 1. pre_regatta -> fetches One Call 4.0 daily weather in 1 call and renders HTML & MD
        models_pre = _PreRegattaStubGeminiModels("pre_regatta")
        agent = MorningBriefingAgent(
            client=SimpleNamespace(models=models_pre),
            weather_provider=owm_provider,
            tide_fetcher=lambda *args, **kwargs: {"available": False},
        )
        brief_pre = agent.generate_briefing(
            regatta=regatta,
            provider=_StubRegattaProvider(),
            regatta_dir=regatta_dir,
            request=BriefingRequest(phase="pre_regatta", target_date="2027-01-09", total_race_days=2),
            race_days=race_days,
            as_of=as_of,
        )

        assert "get_daily_regatta_weather" in models_pre.declared_tool_names
        assert daily_calls["count"] == 1
        assert brief_pre.weather_briefing is None
        assert brief_pre.daily_weather is not None
        assert len(brief_pre.daily_weather.days) == 2
        assert "Breezy 13–17 kt" in brief_pre.daily_weather.headline_summary
        assert len(brief_pre.daily_weather.tactical_notes) == 2
        assert "12.9–17.1 kt" in brief_pre.daily_weather.wind_summary_kts

        html_pre = render_briefing_html(brief_pre, stem="pre_regatta")
        assert 'id="daily-weather-outlook"' in html_pre
        assert "Regatta Daily Weather Outlook" in html_pre
        assert "OWM One Call 4.0" in html_pre
        assert "Regatta Weather Outlook (2 Race Days)" in html_pre
        assert "2027-01-09" in html_pre
        assert "2027-01-10" in html_pre
        assert "17.1 kt" in html_pre
        assert "175&deg; S" in html_pre
        assert "9.7 mm" in html_pre

        md_pre = render_briefing_markdown(brief_pre)
        assert "## Regatta Daily Weather Outlook (2 Race Days)" in md_pre
        assert "### Daily Aggregation Weather Data (OpenWeatherMap One Call API 4.0)" in md_pre
        assert "17.1 kt" in md_pre
        assert "175° S" in md_pre
        assert "9.7 mm (0.38 in)" in md_pre

        # 2. pre_day and end_of_day -> NEVER expose or fetch daily regatta weather
        for non_pre_phase in ("pre_day", "end_of_day"):
            daily_calls["count"] = 0
            models_other = _PreRegattaStubGeminiModels(non_pre_phase)
            agent_other = MorningBriefingAgent(
                client=SimpleNamespace(models=models_other),
                weather_provider=owm_provider,
                tide_fetcher=lambda *args, **kwargs: {"available": False},
            )
            brief_other = agent_other.generate_briefing(
                regatta=regatta,
                provider=_StubRegattaProvider(),
                regatta_dir=regatta_dir,
                request=BriefingRequest(
                    phase=non_pre_phase,  # type: ignore[arg-type]
                    target_date="2027-01-09",
                    day_number=1,
                    total_race_days=2,
                ),
                race_days=race_days,
                as_of=as_of,
            )
            assert "get_daily_regatta_weather" not in models_other.declared_tool_names
            assert daily_calls["count"] == 0
            assert brief_other.daily_weather is None

            # Even if daily_weather is manually present on a non-pre_regatta object, renderer suppresses it
            brief_forced = brief_other.model_copy(update={"daily_weather": brief_pre.daily_weather})
            assert 'id="daily-weather-outlook"' not in render_briefing_html(
                brief_forced, stem=f"day_01_{non_pre_phase}"
            )
            assert "Regatta Daily Weather Outlook" not in render_briefing_markdown(brief_forced)

