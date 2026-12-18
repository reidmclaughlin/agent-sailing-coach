"""Unit, integration, and live smoke tests for NOAA CO-OPS tidal/current retrieval and synthesis."""

from datetime import datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
import pytest

from src.agent.briefing_agent import MorningBriefingAgent
from src.briefing.scheduler import BriefingRequest
from src.models.briefing import (
    EventPageMetadata,
    LogisticsChecklist,
    RaceDaySchedule,
    RegattaBriefing,
    RegattaBriefingSynthesis,
    RegattaSummary,
    ResultsExtractionResult,
    TacticalTideCurrentAnalysis,
    TidalCurrentBriefing,
    VenueLocation,
)
from src.models.regatta import EventDocument, RegattaExtractionResult, RegattaInput
from src.providers.base import RegattaProvider
from src.render.briefing_renderer import (
    render_briefing_html,
    render_briefing_markdown,
    render_tides_currents_html,
    write_briefing_outputs,
)
from src.tools.noaa_tides import get_tidal_current_brief, haversine_nm

ANNAPOLIS_LAT = 38.9784
ANNAPOLIS_LON = -76.4922
TZ_NY = ZoneInfo("America/New_York")


def _sample_tide_catalog() -> dict:
    return {
        "count": 3,
        "stations": [
            {"id": "8575512", "name": "Annapolis", "state": "MD", "lat": 38.983278, "lng": -76.481583, "type": "R"},
            {"id": "8574680", "name": "Baltimore", "state": "MD", "lat": 39.266944, "lng": -76.579444, "type": "R"},
            {"id": "BAD_NULL", "name": "Missing Coords", "state": "MD", "lat": None, "lng": None},
        ],
    }


def _sample_current_pred_catalog() -> dict:
    # Includes multi-bin duplicate for cb0301 (Reference 'R') and a closer Subordinate ('S') station ACT4176
    return {
        "count": 4,
        "stations": [
            {
                "id": "ACT4176",
                "name": "Severn River Entrance",
                "state": "MD",
                "lat": 38.9717,
                "lng": -76.4683,
                "type": "S",
                "currbin": 1,
                "depth": 5.0,
            },
            {
                "id": "cb0301",
                "name": "Chesapeake Bay Bridge",
                "state": "MD",
                "lat": 38.9910,
                "lng": -76.3750,
                "type": "R",
                "currbin": 5,
                "depth": 22.0,
            },
            {
                "id": "cb0301",
                "name": "Chesapeake Bay Bridge",
                "state": "MD",
                "lat": 38.9910,
                "lng": -76.3750,
                "type": "R",
                "currbin": 1,
                "depth": 6.0,
            },
            {
                "id": "cb0801",
                "name": "Baltimore Harbor Approach",
                "state": "MD",
                "lat": 39.2050,
                "lng": -76.5250,
                "type": "R",
                "currbin": 1,
                "depth": 10.0,
            },
        ],
    }


def _sample_live_ports_catalog(near_ports: bool = True) -> dict:
    if near_ports:
        return {
            "count": 2,
            "stations": [
                {"id": "cb0301", "name": "Chesapeake Bay Bridge PORTS", "state": "MD", "lat": 38.9910, "lng": -76.3750},
                {"id": "cb0102", "name": "Cape Henry PORTS", "state": "VA", "lat": 36.9590, "lng": -76.0120},
            ],
        }
    return {
        "count": 1,
        "stations": [
            {"id": "cb0102", "name": "Cape Henry PORTS", "state": "VA", "lat": 36.9590, "lng": -76.0120},
        ],
    }


def _build_mock_noaa_handler(
    calls_log: list[tuple[str, dict[str, str]]],
    *,
    near_ports: bool = True,
    fail_stations_api: bool = False,
    tide_error: dict | None = None,
    subordinate_error: dict | None = None,
    timeout_on_product: str | None = None,
):
    def handler(request: httpx.Request) -> httpx.Response:
        parsed = urlsplit(str(request.url))
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        calls_log.append((parsed.path, qs))

        if parsed.path.endswith("/stations.json"):
            if fail_stations_api:
                raise httpx.ConnectTimeout("Simulated NOAA stations metadata timeout")
            st_type = qs.get("type")
            if st_type == "tidepredictions":
                return httpx.Response(200, json=_sample_tide_catalog())
            if st_type == "currentpredictions":
                return httpx.Response(200, json=_sample_current_pred_catalog())
            if st_type == "currents":
                return httpx.Response(200, json=_sample_live_ports_catalog(near_ports=near_ports))
            return httpx.Response(404, json={"error": {"message": "Unknown station type"}})

        if parsed.path.endswith("/datagetter"):
            product = qs.get("product", "")
            station = qs.get("station", "")
            interval = qs.get("interval", "")

            if timeout_on_product and product == timeout_on_product:
                raise httpx.ReadTimeout(f"Simulated timeout for {product}")

            if product == "predictions":
                if tide_error is not None:
                    return httpx.Response(200, json=tide_error)
                return httpx.Response(
                    200,
                    json={
                        "predictions": [
                            {"t": "2026-11-21 04:10", "v": "0.22", "type": "L"},
                            {"t": "2026-11-21 10:35", "v": "1.64", "type": "H"},
                            {"t": "2026-11-21 16:50", "v": "0.18", "type": "L"},
                        ]
                    },
                )

            if product == "currents_predictions":
                if station == "ACT4176" and interval == "h":
                    # NOAA rejects hourly queries on Subordinate ('S') stations — test must assert this is NEVER called!
                    return httpx.Response(
                        200,
                        json={"error": {"message": "Hourly predictions are not supported for subordinate stations."}},
                    )
                if station == "ACT4176" and subordinate_error is not None:
                    return httpx.Response(200, json=subordinate_error)

                if interval == "max_slack":
                    return httpx.Response(
                        200,
                        json={
                            "current_predictions": {
                                "units": "knots",
                                "cp": [
                                    {
                                        "Time": "2026-11-21 08:15",
                                        "Type": "flood",
                                        "Velocity_Major": "0.55",
                                        "meanFloodDir": "012",
                                        "meanEbbDir": "194",
                                    },
                                    {
                                        "Time": "2026-11-21 11:05",
                                        "Type": "slack",
                                        "Velocity_Major": "0.00",
                                        "meanFloodDir": "012",
                                        "meanEbbDir": "194",
                                    },
                                    {
                                        "Time": "2026-11-21 14:20",
                                        "Type": "ebb",
                                        "Velocity_Major": "-0.88",
                                        "meanFloodDir": "012",
                                        "meanEbbDir": "194",
                                    },
                                ],
                            }
                        },
                    )

                if interval == "h":
                    return httpx.Response(
                        200,
                        json={
                            "current_predictions": {
                                "units": "knots",
                                "cp": [
                                    {"Time": "2026-11-21 08:00", "Velocity_Major": "0.48", "meanFloodDir": "015", "meanEbbDir": "195"},
                                    {"Time": "2026-11-21 09:00", "Velocity_Major": "0.35", "meanFloodDir": "015", "meanEbbDir": "195"},
                                    {"Time": "2026-11-21 11:00", "Velocity_Major": "0.00", "meanFloodDir": "015", "meanEbbDir": "195"},
                                    {"Time": "2026-11-21 13:00", "Velocity_Major": "-0.62", "meanFloodDir": "015", "meanEbbDir": "195"},
                                    {"Time": "2026-11-21 15:00", "Velocity_Major": "-0.81", "meanFloodDir": "015", "meanEbbDir": "195"},
                                    {"Time": "2026-11-21 18:00", "Velocity_Major": "-0.30", "meanFloodDir": "015", "meanEbbDir": "195"},
                                ],
                            }
                        },
                    )

            if product == "currents":
                return httpx.Response(
                    200,
                    json={
                        "metadata": {"id": station, "name": "Chesapeake Bay Bridge PORTS"},
                        "data": [{"t": "2026-11-21 12:06", "s": "0.74", "d": "198.0", "b": "1"}],
                    },
                )

        return httpx.Response(404, json={"error": {"message": "Unhandled mock endpoint"}})

    return handler


def test_haversine_distance_and_station_ranking_reference_vs_subordinate(tmp_path: Path):
    # Sanity check Haversine distance: 1 degree of latitude == ~60.0 nautical miles
    assert haversine_nm(38.0, -76.0, 39.0, -76.0) == pytest.approx(60.0, abs=0.2)
    assert haversine_nm(ANNAPOLIS_LAT, ANNAPOLIS_LON, ANNAPOLIS_LAT, ANNAPOLIS_LON) == 0.0

    calls_log: list[tuple[str, dict[str, str]]] = []
    handler = _build_mock_noaa_handler(calls_log, near_ports=True)
    as_of = datetime(2026, 11, 21, 12, 10, tzinfo=TZ_NY)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = get_tidal_current_brief(
            ANNAPOLIS_LAT,
            ANNAPOLIS_LON,
            race_date="2026-11-21",
            window_start="09:00",
            window_end="16:30",
            cache_dir=tmp_path / "noaa_cache",
            http_client=client,
            as_of=as_of,
        )

    # Validate Pydantic schema roundtrip
    brief = TidalCurrentBriefing.model_validate(result)
    assert brief.race_date == "2026-11-21"
    assert brief.window_start == "2026-11-21T09:00:00-05:00"
    assert brief.window_end == "2026-11-21T16:30:00-05:00"

    # Nearest tide station: Annapolis 8575512 (< 1 nm away)
    assert brief.tide_station is not None
    assert brief.tide_station.station_id == "8575512"
    assert brief.tide_station.distance_nm < 1.0
    assert len(brief.tide_events) == 3
    assert [ev.in_race_window for ev in brief.tide_events] == [False, True, False]
    assert brief.tide_events[1].timestamp == "2026-11-21T10:35:00-05:00"
    assert brief.tide_events[1].height_ft == pytest.approx(1.64)

    # 2 nearest DISTINCT current stations: ACT4176 (Subordinate 'S') then cb0301 (Reference 'R', shallowest bin 1)
    assert len(brief.current_stations) == 2
    st_sub, st_ref = brief.current_stations
    assert st_sub.station.station_id == "ACT4176"
    assert st_sub.station.station_type == "S"
    assert st_sub.hourly_curve_supported is False
    assert st_sub.hourly_curve == []
    assert st_sub.hourly_race_window == []
    assert len(st_sub.max_slack_events) == 3
    assert st_sub.max_slack_events[2].event_type == "ebb"
    assert st_sub.max_slack_events[2].velocity_kts == pytest.approx(0.88)
    assert st_sub.max_slack_events[2].direction_deg == pytest.approx(194.0)

    assert st_ref.station.station_id == "cb0301"
    assert st_ref.station.station_type == "R"
    assert st_ref.station.currbin == 1  # Shallowest bin selected during deduplication
    assert st_ref.hourly_curve_supported is True
    assert len(st_ref.hourly_curve) == 6
    assert len(st_ref.hourly_race_window) == 4  # 09:00, 11:00, 13:00, 15:00 within 09:00-16:30
    assert all(pt.in_race_window for pt in st_ref.hourly_race_window)

    # STRICT GUARDRAIL: interval=h MUST NEVER be sent for Subordinate ('S') station ACT4176
    hourly_calls = [
        qs for path, qs in calls_log if path.endswith("/datagetter") and qs.get("interval") == "h"
    ]
    assert len(hourly_calls) == 1
    assert hourly_calls[0]["station"] == "cb0301"
    assert all(qs["station"] != "ACT4176" for qs in hourly_calls)

    # Live PORTS nowcast runs because cb0301 is ~5.5 nm (<= 15 nm) AND race_date is today
    assert brief.live_nowcast is not None
    assert brief.live_nowcast.station.station_id == "cb0301"
    assert brief.live_nowcast.speed_kts == pytest.approx(0.74)
    assert brief.live_nowcast.direction_deg == pytest.approx(198.0)
    assert brief.live_nowcast.timestamp == "2026-11-21T12:06:00-05:00"

    # Zero naive timestamps anywhere in payload
    for ts in (
        [brief.fetched_at, brief.window_start, brief.window_end, brief.live_nowcast.timestamp]
        + [e.timestamp for e in brief.tide_events]
        + [e.timestamp for cs in brief.current_stations for e in cs.max_slack_events]
        + [p.timestamp for cs in brief.current_stations for p in cs.hourly_curve]
    ):
        assert datetime.fromisoformat(ts).tzinfo is not None


def test_station_metadata_cache_30_day_ttl_and_stale_fallback(tmp_path: Path):
    cache_dir = tmp_path / "noaa_stations"
    day0 = datetime(2026, 11, 21, 9, 0, tzinfo=TZ_NY)

    calls_1: list[tuple[str, dict[str, str]]] = []
    with httpx.Client(transport=httpx.MockTransport(_build_mock_noaa_handler(calls_1))) as client:
        get_tidal_current_brief(
            ANNAPOLIS_LAT, ANNAPOLIS_LON, race_date="2026-11-21", cache_dir=cache_dir, http_client=client, as_of=day0
        )
    station_calls_1 = [qs for path, qs in calls_1 if path.endswith("/stations.json")]
    assert len(station_calls_1) == 3
    assert (cache_dir / "tidepredictions.json").exists()
    assert (cache_dir / "currentpredictions.json").exists()
    assert (cache_dir / "currents.json").exists()

    # 15 days later (within 30-day TTL): 0 calls to /stations.json!
    calls_2: list[tuple[str, dict[str, str]]] = []
    with httpx.Client(transport=httpx.MockTransport(_build_mock_noaa_handler(calls_2))) as client:
        get_tidal_current_brief(
            ANNAPOLIS_LAT,
            ANNAPOLIS_LON,
            race_date="2026-12-06",
            cache_dir=cache_dir,
            http_client=client,
            as_of=day0 + timedelta(days=15),
        )
    station_calls_2 = [qs for path, qs in calls_2 if path.endswith("/stations.json")]
    assert len(station_calls_2) == 0

    # 31 days later (> 30-day TTL) with NOAA stations endpoint timing out -> falls back to stale cache cleanly!
    calls_3: list[tuple[str, dict[str, str]]] = []
    with httpx.Client(
        transport=httpx.MockTransport(_build_mock_noaa_handler(calls_3, fail_stations_api=True))
    ) as client:
        res3 = get_tidal_current_brief(
            ANNAPOLIS_LAT,
            ANNAPOLIS_LON,
            race_date="2026-12-22",
            cache_dir=cache_dir,
            http_client=client,
            as_of=day0 + timedelta(days=31),
        )
    assert res3["tide_station"]["station_id"] == "8575512"
    assert len(res3["current_stations"]) == 2
    assert any("stale local cache" in w for w in res3["warnings"])


def test_live_ports_gating_future_date_and_over_15nm(tmp_path: Path):
    as_of = datetime(2026, 11, 21, 9, 0, tzinfo=TZ_NY)

    # 1. Future race_date (tomorrow) -> skip live PORTS query (0 product=currents calls)
    calls_future: list[tuple[str, dict[str, str]]] = []
    with httpx.Client(
        transport=httpx.MockTransport(_build_mock_noaa_handler(calls_future, near_ports=True))
    ) as client:
        res_future = get_tidal_current_brief(
            ANNAPOLIS_LAT,
            ANNAPOLIS_LON,
            race_date="2026-11-22",
            cache_dir=tmp_path / "cache_future",
            http_client=client,
            as_of=as_of,
        )
    assert res_future["live_nowcast"] is None
    assert not any(qs.get("product") == "currents" for _, qs in calls_future)

    # 2. Today's date, but nearest live PORTS station is > 15 nm away (Cape Henry ~125 nm) -> skip live PORTS query
    calls_far: list[tuple[str, dict[str, str]]] = []
    with httpx.Client(
        transport=httpx.MockTransport(_build_mock_noaa_handler(calls_far, near_ports=False))
    ) as client:
        res_far = get_tidal_current_brief(
            ANNAPOLIS_LAT,
            ANNAPOLIS_LON,
            race_date="2026-11-21",
            cache_dir=tmp_path / "cache_far",
            http_client=client,
            as_of=as_of,
        )
    assert res_far["live_nowcast"] is None
    assert not any(qs.get("product") == "currents" for _, qs in calls_far)


def test_noaa_error_payloads_timeouts_and_invalid_coordinates(tmp_path: Path):
    as_of = datetime(2026, 11, 21, 9, 0, tzinfo=TZ_NY)

    # 1. NOAA JSON {"error": ...} on tide & subordinate station -> degrades gracefully, still returns Reference station
    calls_err: list[tuple[str, dict[str, str]]] = []
    with httpx.Client(
        transport=httpx.MockTransport(
            _build_mock_noaa_handler(
                calls_err,
                tide_error={"error": {"message": "No tide data for requested date."}},
                subordinate_error={"error": {"message": "Subordinate station temporarily unavailable."}},
            )
        )
    ) as client:
        res_err = get_tidal_current_brief(
            ANNAPOLIS_LAT,
            ANNAPOLIS_LON,
            race_date="2026-11-21",
            cache_dir=tmp_path / "cache_err",
            http_client=client,
            as_of=as_of,
        )
    assert res_err["tide_events"] == []
    assert any("No tide data" in w for w in res_err["warnings"])
    assert any("Subordinate station temporarily unavailable" in w for w in res_err["warnings"])
    # Reference station cb0301 still succeeds cleanly
    assert len(res_err["current_stations"]) == 2
    assert len(res_err["current_stations"][1]["max_slack_events"]) == 3
    assert len(res_err["current_stations"][1]["hourly_race_window"]) == 4

    # 2. Timeout on live PORTS product=currents -> returns live_nowcast=None with warning, does not crash
    calls_to: list[tuple[str, dict[str, str]]] = []
    with httpx.Client(
        transport=httpx.MockTransport(
            _build_mock_noaa_handler(calls_to, timeout_on_product="currents")
        )
    ) as client:
        res_to = get_tidal_current_brief(
            ANNAPOLIS_LAT,
            ANNAPOLIS_LON,
            race_date="2026-11-21",
            cache_dir=tmp_path / "cache_to",
            http_client=client,
            as_of=as_of,
        )
    assert res_to["live_nowcast"] is None
    assert any("timeout" in w.lower() for w in res_to["warnings"])
    assert len(res_to["tide_events"]) == 3

    # 3. Out-of-range coordinates -> structured warning payload without crashing
    res_bad = get_tidal_current_brief(999.0, -76.49, race_date="2026-11-21", cache_dir=tmp_path / "cache_bad")
    assert res_bad["tide_station"] is None
    assert any("Out-of-range" in w for w in res_bad["warnings"])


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
            scraped_at="2026-11-21T08:00:00-05:00",
        )

    def ensure_documents(self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False):
        md_dir = regatta_dir / "md"
        md_dir.mkdir(parents=True, exist_ok=True)
        si_path = md_dir / "Sailing_Instructions.md"
        si_path.write_text(
            "Venue: Annapolis Yacht Club (38.9784, -76.4922). First warning 11:00 EST. VHF 71.",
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


def test_agent_and_renderer_end_to_end_with_mocked_noaa(tmp_path: Path):
    as_of = datetime(2026, 11, 21, 9, 0, tzinfo=TZ_NY)
    calls_log: list[tuple[str, dict[str, str]]] = []
    handler = _build_mock_noaa_handler(calls_log, near_ports=True)
    cache_dir = tmp_path / "noaa_cache"

    def mocked_tide_fetcher(lat, lon, race_date=None, window_start="09:00", window_end="16:30", **kwargs):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            return get_tidal_current_brief(
                lat,
                lon,
                race_date=race_date,
                window_start=window_start,
                window_end=window_end,
                cache_dir=cache_dir,
                http_client=client,
                as_of=kwargs.get("as_of", as_of),
            )

    captured = {"tool_names": [], "stage2_sys": "", "stage2_prompt": ""}

    class _StubGeminiModels:
        def __init__(self) -> None:
            self.turn = 0

        def generate_content(self, *, model, contents, config):
            self.turn += 1
            for t in config.tools or []:
                for fd in t.function_declarations or []:
                    if fd.name not in captured["tool_names"]:
                        captured["tool_names"].append(fd.name)

            if self.turn == 1:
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
            if self.turn == 2:
                return SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(
                            name="get_tidal_current_brief",
                            args={
                                "lat": ANNAPOLIS_LAT,
                                "lon": ANNAPOLIS_LON,
                                "race_date": "2026-11-21",
                                "window_start": "09:00",
                                "window_end": "16:30",
                            },
                        )
                    ],
                    candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
                    text="",
                )
            if getattr(config, "response_schema", None) is RegattaBriefingSynthesis:
                captured["stage2_sys"] = config.system_instruction or ""
                captured["stage2_prompt"] = str(contents)
                brief = RegattaBriefingSynthesis(
                    regatta_id="50577",
                    regatta_name="AYC Frostbite Series 1",
                    provider="yachtscoring",
                    event_url="https://www.yachtscoring.com/emenu.cfm?eID=50577",
                    phase="pre_day",
                    generated_at="2026-11-21T09:00:00-05:00",
                    target_date="2026-11-21",
                    day_number=1,
                    total_race_days=6,
                    headline="Day 1 Morning Briefing — J/105",
                    executive_summary="Two races scheduled on the Severn River with an 11:00 EST first warning.",
                    regatta_summary=RegattaSummary(
                        regatta_name="AYC Frostbite Series 1",
                        start_date="2026-11-21",
                        end_date="2026-12-20",
                        race_days=[
                            RaceDaySchedule(
                                day_number=1,
                                date="2026-11-21",
                                day_of_week="Saturday",
                                first_warning_time="11:00 EST",
                                scheduled_races=2,
                            )
                        ],
                        venue=VenueLocation(
                            venue_name="Annapolis Yacht Club",
                            racing_area="Severn River",
                            latitude=ANNAPOLIS_LAT,
                            longitude=ANNAPOLIS_LON,
                            coordinate_source="document",
                            timezone="America/New_York",
                        ),
                    ),
                    tidal_tactical_analysis=TacticalTideCurrentAnalysis(
                        race_window_timeline="High tide at 10:35 EST (1.64 ft MLLW); slack water at 11:05 EST transitions to building ebb peaking at 0.88 kt @ 194°T by 14:20 EST.",
                        starting_strategy_and_line_bias="With building southerly ebb (194°T) against a NW breeze, watch for current-induced boat-end bias and sag-back risk away from the line on later starts.",
                        upwind_downwind_relief_strategy="Stay inside shallow Eastport/Greenbury relief against adverse afternoon ebb upwind, then ride the main Severn channel conveyor belt downwind.",
                        observed_vs_predicted_anomaly="Live Bay Bridge PORTS meter (cb0301) reads 0.74 kt @ 198°T at 12:06 EST, running ~0.12 kt stronger and ~30 min earlier than harmonic predictions.",
                    ),
                    next_day_logistics=LogisticsChecklist(vhf_channels=["VHF Ch 71"]),
                    action_items=["Confirm starting line current drift before 11:00 warning."],
                )
                return SimpleNamespace(parsed=brief, text=brief.model_dump_json())

            return SimpleNamespace(function_calls=[], candidates=[], text="Research complete.")

    agent = MorningBriefingAgent(
        client=SimpleNamespace(models=_StubGeminiModels()),
        tide_fetcher=mocked_tide_fetcher,
    )
    regatta = RegattaInput(regatta_id="50577", name="AYC Frostbite Series 1", boat_class="J/105")
    race_days = [RaceDaySchedule(day_number=1, date="2026-11-21", first_warning_time="11:00 EST", scheduled_races=2)]

    briefing = agent.generate_briefing(
        regatta=regatta,
        provider=_StubRegattaProvider(),
        regatta_dir=tmp_path / "regattas" / regatta.slug,
        request=BriefingRequest(phase="pre_day", target_date="2026-11-21", day_number=1, total_race_days=6),
        race_days=race_days,
        as_of=as_of,
    )

    # Tool was declared and Stage 2 prompt required all 4 tactical sections
    assert "get_tidal_current_brief" in captured["tool_names"]
    assert "Tactical Tide & Current Brief" in captured["stage2_sys"]
    assert "race_window_timeline" in captured["stage2_prompt"]
    assert "starting_strategy_and_line_bias" in captured["stage2_prompt"]
    assert "upwind_downwind_relief_strategy" in captured["stage2_prompt"]
    assert "observed_vs_predicted_anomaly" in captured["stage2_prompt"]

    # Deterministic NOAA telemetry attached while preserving Gemini's 4-section tactical synthesis
    tb = briefing.tidal_current_briefing
    assert tb is not None
    assert tb.tide_station is not None and tb.tide_station.station_id == "8575512"
    assert len(tb.tide_events) == 3
    assert len(tb.current_stations) == 2
    assert tb.live_nowcast is not None and tb.live_nowcast.station.station_id == "cb0301"
    assert tb.tactical_analysis is not None
    assert "10:35 EST" in tb.tactical_analysis.race_window_timeline
    assert "sag-back" in tb.tactical_analysis.starting_strategy_and_line_bias
    assert "conveyor belt" in tb.tactical_analysis.upwind_downwind_relief_strategy
    assert "cb0301" in tb.tactical_analysis.observed_vs_predicted_anomaly

    # Verify Markdown & HTML rendering of all 4 sections + NOAA tables (both sample stations are > 0.25 nm -> Tide-Primary Mode)
    assert tb.has_local_current_station is False
    assert tb.tactical_weighting == "tide_primary_current_summary"
    assert "TIDE-PRIMARY MODE" in captured["stage2_prompt"]

    md = render_briefing_markdown(briefing)
    assert "## Tactical Tide & Current Brief" in md
    assert "Tide-Primary Mode" in md
    assert "Tide-Primary Tactical Weighting:" in md
    assert "### 1. Race Window Timeline" in md
    assert "### 2. Starting Strategy & Line Bias" in md
    assert "### 3. Upwind & Downwind Relief / Conveyor Strategy" in md
    assert "### 4. Observed vs. Predicted Anomaly Check" in md
    assert "8575512" in md
    assert "ACT4176" in md
    assert "cb0301" in md
    assert "Distant Current Reference" in md
    assert "Distant Hourly Current Reference (Race Window)" in md

    stem = "day_01_2026-11-21_pre_day"
    out_paths = write_briefing_outputs(briefing, tmp_path / "regattas" / regatta.slug / "briefings", stem=stem)
    assert "tides_currents_html" in out_paths
    assert out_paths["tides_currents_html"].name == f"{stem}_tides_currents.html"
    assert out_paths["tides_currents_html"].exists()

    html = out_paths["html"].read_text(encoding="utf-8")
    assert "Tactical Tide &amp; Current Brief" in html
    assert "Tide-Primary Mode" in html
    assert "Tide-Primary Tactical Weighting:" in html
    assert "1. Race Window Timeline" in html
    assert "2. Starting Strategy &amp; Line Bias" in html
    assert "3. Upwind &amp; Downwind Relief / Conveyor Strategy" in html
    assert "4. Observed vs. Predicted Anomaly Check" in html
    assert "Live PORTS Active" in html
    assert f"{stem}_tides_currents.html?from={stem}.html" in html
    assert "<th>Height (ft MLLW)</th>" not in html
    assert "Distant Hourly Current Reference (Race Window)" not in html

    tc_html = out_paths["tides_currents_html"].read_text(encoding="utf-8")
    assert 'id="tide-predictions"' in tc_html
    assert "Tide Predictions (MLLW)" in tc_html
    assert "<th>Height (ft MLLW)</th>" in tc_html
    assert "Distant Current Reference" in tc_html
    assert "Distant Hourly Current Reference (Race Window)" in tc_html
    assert "8575512" in tc_html
    assert "ACT4176" in tc_html
    assert "cb0301" in tc_html
    assert f'href="{stem}.html"' in tc_html

    hub_html = out_paths["hub"].read_text(encoding="utf-8")
    assert f"{stem}_tides_currents.html?from={stem}.html" in hub_html


def test_current_proximity_threshold_local_vs_distant_and_prompt_branching(tmp_path: Path):
    as_of = datetime(2026, 11, 21, 9, 0, tzinfo=TZ_NY)

    # 1. Query right next to Reference station cb0301 (~0.06 nm away, <= 0.25 nm) -> local current mode
    calls_local: list[tuple[str, dict[str, str]]] = []
    with httpx.Client(transport=httpx.MockTransport(_build_mock_noaa_handler(calls_local))) as client:
        res_local = get_tidal_current_brief(
            38.9900,  # ~0.06 nm south of cb0301 (38.9910, -76.3750)
            -76.3750,
            race_date="2026-11-21",
            cache_dir=tmp_path / "cache_local",
            http_client=client,
            as_of=as_of,
        )
    brief_local = TidalCurrentBriefing.model_validate(res_local)
    assert brief_local.current_proximity_threshold_nm == pytest.approx(0.25)
    assert brief_local.has_local_current_station is True
    assert brief_local.tactical_weighting == "current_and_tide"
    assert brief_local.nearest_current_distance_nm is not None
    assert brief_local.nearest_current_distance_nm <= 0.25
    assert brief_local.current_stations[0].station.station_id == "cb0301"
    assert brief_local.current_stations[0].is_local_to_course is True
    assert brief_local.current_stations[1].is_local_to_course is False

    # 2. Query at Annapolis (~1.19 nm from nearest current station ACT4176, > 0.25 nm) -> tide-primary mode
    calls_dist: list[tuple[str, dict[str, str]]] = []
    with httpx.Client(transport=httpx.MockTransport(_build_mock_noaa_handler(calls_dist))) as client:
        res_dist = get_tidal_current_brief(
            ANNAPOLIS_LAT,
            ANNAPOLIS_LON,
            race_date="2026-11-21",
            cache_dir=tmp_path / "cache_dist",
            http_client=client,
            as_of=as_of,
        )
    brief_dist = TidalCurrentBriefing.model_validate(res_dist)
    assert brief_dist.has_local_current_station is False
    assert brief_dist.tactical_weighting == "tide_primary_current_summary"
    assert brief_dist.nearest_current_distance_nm is not None
    assert brief_dist.nearest_current_distance_nm > 0.25
    assert all(not cs.is_local_to_course for cs in brief_dist.current_stations)

    # 3. Verify Stage 2 prompt & renderer use LOCAL CURRENT + TIDE MODE when a station is <= 0.25 nm
    captured = {"stage2_prompt": ""}

    def local_tide_fetcher(lat, lon, race_date=None, window_start="09:00", window_end="16:30", **kwargs):
        return res_local

    class _LocalModels:
        def __init__(self) -> None:
            self.turn = 0

        def generate_content(self, *, model, contents, config):
            self.turn += 1
            if self.turn == 1:
                return SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(
                            name="get_tidal_current_brief",
                            args={"lat": 38.9900, "lon": -76.3750, "race_date": "2026-11-21"},
                        )
                    ],
                    candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
                    text="",
                )
            if getattr(config, "response_schema", None) is RegattaBriefingSynthesis:
                captured["stage2_prompt"] = str(contents)
                draft = RegattaBriefingSynthesis(
                    regatta_id="50577",
                    regatta_name="AYC Frostbite Series 1",
                    provider="yachtscoring",
                    event_url="https://www.yachtscoring.com/emenu.cfm?eID=50577",
                    phase="pre_day",
                    generated_at="2026-11-21T09:00:00-05:00",
                    target_date="2026-11-21",
                    day_number=1,
                    total_race_days=6,
                    headline="Bay Bridge Morning Briefing",
                    executive_summary="Racing adjacent to Chesapeake Bay Bridge.",
                    regatta_summary=RegattaSummary(
                        regatta_name="AYC Frostbite Series 1",
                        venue=VenueLocation(
                            venue_name="Bay Bridge",
                            latitude=38.9900,
                            longitude=-76.3750,
                            coordinate_source="document",
                        ),
                    ),
                    tidal_tactical_analysis=TacticalTideCurrentAnalysis(
                        race_window_timeline="Local cb0301 turns slack at 11:05 EST then ebbs 0.88 kt @ 194°T.",
                        starting_strategy_and_line_bias="Strong local ebb favors the boat end.",
                        upwind_downwind_relief_strategy="Work out of the main channel upwind.",
                        observed_vs_predicted_anomaly="Live cb0301 reading aligns with harmonic timing.",
                    ),
                    next_day_logistics=LogisticsChecklist(vhf_channels=["VHF Ch 71"]),
                )
                return SimpleNamespace(parsed=draft, text=draft.model_dump_json())
            return SimpleNamespace(function_calls=[], candidates=[], text="Notes complete.")

    agent = MorningBriefingAgent(client=SimpleNamespace(models=_LocalModels()), tide_fetcher=local_tide_fetcher)
    regatta = RegattaInput(regatta_id="50577", name="AYC Frostbite Series 1", boat_class="J/105")
    out = agent.generate_briefing(
        regatta=regatta,
        provider=_StubRegattaProvider(),
        regatta_dir=tmp_path / "regattas" / regatta.slug,
        request=BriefingRequest(phase="pre_day", target_date="2026-11-21", day_number=1, total_race_days=6),
        race_days=[RaceDaySchedule(day_number=1, date="2026-11-21", first_warning_time="11:00 EST")],
        as_of=as_of,
    )

    assert "LOCAL CURRENT + TIDE MODE" in captured["stage2_prompt"]
    assert "TIDE-PRIMARY MODE" not in captured["stage2_prompt"]
    md_local = render_briefing_markdown(out)
    assert "Local Current + Tide" in md_local
    assert "Tide-Primary Tactical Weighting:" not in md_local
    assert "### Current Turns — Chesapeake Bay Bridge" in md_local
    assert "#### Hourly Race-Window Current Curve — Chesapeake Bay Bridge" in md_local
    assert "### Distant Current Reference — Severn River Entrance" in md_local

    html_local = render_briefing_html(out, stem="day_01_local")
    assert "Local Current (&le; 0.25 nm)" in html_local
    assert "Tide-Primary Tactical Weighting:" not in html_local
    assert "day_01_local_tides_currents.html?from=day_01_local.html" in html_local
    assert "Hourly Race-Window Current Curve" not in html_local

    tc_local = render_tides_currents_html(out, default_back_href="day_01_local.html")
    assert "Local Current (&le; 0.25 nm)" in tc_local
    assert "Tide-Primary Tactical Weighting:" not in tc_local
    assert "Tide Predictions (MLLW)" in tc_local
    assert "Current Turns" in tc_local
    assert "Hourly Race-Window Current Curve" in tc_local
    assert "Distant Current Reference" in tc_local


def test_stage2_response_schema_excludes_raw_telemetry_submodels():
    """Guard against Gemini 400 'too many states for serving' by keeping Stage 2 response_schema slim."""
    schema = RegattaBriefingSynthesis.model_json_schema()
    defs = set(schema.get("$defs", {}).keys())
    for forbidden in (
        "WeatherTimelineStep",
        "WeatherAlert",
        "WeatherBriefing",
        "NOAAStationInfo",
        "TideEvent",
        "CurrentTurnEvent",
        "HourlyCurrentPoint",
        "CurrentStationPredictions",
        "LiveCurrentObservation",
        "TidalCurrentBriefing",
    ):
        assert forbidden not in defs
    assert "TacticalTideCurrentAnalysis" in defs
    assert "WeatherCommentaryDraft" in defs
    assert len(json.dumps(schema)) < 20000


def test_pre_regatta_omits_tidal_target_and_rendering():
    from src.agent.briefing_agent import _resolve_tidal_target
    from src.render.briefing_renderer import _has_tides_currents_tables, render_briefing_html, render_briefing_markdown

    days = [RaceDaySchedule(day_number=1, date="2027-01-09", first_warning_time="12:00")]
    req = BriefingRequest(phase="pre_regatta", target_date="2027-01-09")
    assert _resolve_tidal_target(req, days) == (None, None)

    brief = RegattaBriefing(
        regatta_id="2027-viper-winter-series-1",
        regatta_name="2027 Viper Winter Series 1",
        provider="manual",
        event_url="manual://2027-viper-winter-series-1",
        phase="pre_regatta",
        generated_at="2026-12-08T15:00:00-05:00",
        headline="Pre-Regatta Overview",
        executive_summary="Overview.",
        regatta_summary=RegattaSummary(
            regatta_name="2027 Viper Winter Series 1",
            venue=VenueLocation(venue_name="SSS", latitude=27.33, longitude=-82.53),
        ),
        tidal_current_briefing=TidalCurrentBriefing(
            query_lat=27.33,
            query_lon=-82.53,
            race_date="2027-01-09",
            window_start="2027-01-09T10:00:00-05:00",
            window_end="2027-01-09T17:00:00-05:00",
            fetched_at="2026-12-08T15:00:00-05:00",
        ),
        next_day_logistics=LogisticsChecklist(),
    )
    assert _has_tides_currents_tables(brief) is False
    assert "Tactical Tide" not in render_briefing_markdown(brief)
    assert 'id="tidal-current-briefing"' not in render_briefing_html(brief, stem="pre_regatta")


def test_live_noaa_smoke_annapolis_severn_river(tmp_path: Path):
    """Live smoke test against real NOAA CO-OPS APIs for Annapolis / Severn River (38.9784, -76.4922)."""
    result = get_tidal_current_brief(
        ANNAPOLIS_LAT,
        ANNAPOLIS_LON,
        race_date=None,  # defaults to today
        window_start="09:00",
        window_end="16:30",
        cache_dir=tmp_path / "live_noaa_cache",
    )
    brief = TidalCurrentBriefing.model_validate(result)

    # Verify real NOAA discovery around Annapolis / Severn River
    assert brief.tide_station is not None, f"No tide station returned; warnings={brief.warnings}"
    assert brief.tide_station.station_id == "8575512"  # Annapolis, MD
    assert brief.tide_station.distance_nm < 2.0
    assert len(brief.tide_events) >= 2

    assert len(brief.current_stations) == 2
    assert brief.current_stations[0].station.station_id != brief.current_stations[1].station.station_id
    # At least one of the 2 nearest current stations should return max/slack turns
    assert any(len(cs.max_slack_events) > 0 for cs in brief.current_stations)

    # Subordinate stations must NEVER have hourly curves populated; Reference stations mark hourly_curve_supported=True
    for cs in brief.current_stations:
        if cs.station.station_type == "S":
            assert cs.hourly_curve_supported is False
            assert cs.hourly_curve == []
        elif cs.station.station_type == "R":
            assert cs.hourly_curve_supported is True

    # All returned timestamps must have explicit timezone offsets
    assert datetime.fromisoformat(brief.fetched_at).tzinfo is not None
    for ev in brief.tide_events:
        assert datetime.fromisoformat(ev.timestamp).tzinfo is not None
    for cs in brief.current_stations:
        for ev in cs.max_slack_events:
            assert datetime.fromisoformat(ev.timestamp).tzinfo is not None
        for pt in cs.hourly_curve:
            assert datetime.fromisoformat(pt.timestamp).tzinfo is not None
    if brief.live_nowcast is not None:
        assert datetime.fromisoformat(brief.live_nowcast.timestamp).tzinfo is not None
        assert brief.live_nowcast.station.distance_nm <= 15.0


def test_pre_regatta_omits_tactical_tide_and_current_brief(tmp_path: Path):
    from src.agent.briefing_agent import _resolve_tidal_target
    from src.models.briefing import NOAAStationInfo, TideEvent

    race_days = [
        RaceDaySchedule(day_number=1, date="2027-01-09", day_of_week="Saturday", first_warning_time="12:00 EST"),
        RaceDaySchedule(day_number=2, date="2027-01-10", day_of_week="Sunday", first_warning_time="10:00 EST"),
    ]

    # pre_regatta never schedules a tidal target; pre_day and end_of_day still do
    assert _resolve_tidal_target(BriefingRequest(phase="pre_regatta", target_date="2027-01-09"), race_days) == (
        None,
        None,
    )
    assert _resolve_tidal_target(
        BriefingRequest(phase="pre_day", target_date="2027-01-09", day_number=1), race_days
    ) == ("2027-01-09", "12:00 EST")
    assert _resolve_tidal_target(
        BriefingRequest(phase="end_of_day", target_date="2027-01-09", day_number=1), race_days
    ) == ("2027-01-10", "10:00 EST")

    # Even if a legacy pre_regatta briefing object carries tidal_current_briefing, renderers & outputs suppress it
    legacy_tb = TidalCurrentBriefing(
        query_lat=27.336581,
        query_lon=-82.530855,
        race_date="2027-01-09",
        window_start="2027-01-09T10:00:00-05:00",
        window_end="2027-01-09T16:00:00-05:00",
        window_start_hhmm="10:00",
        window_end_hhmm="16:00",
        fetched_at="2026-12-08T16:30:00-05:00",
        tide_station=NOAAStationInfo(
            station_id="8726384",
            name="Port Manatee",
            latitude=27.638,
            longitude=-82.562,
            distance_nm=18.2,
        ),
        tide_events=[
            TideEvent(
                timestamp="2027-01-09T11:30:00-05:00",
                local_time_label="11:30 EST",
                event_type="H",
                height_ft=1.8,
                in_race_window=True,
            )
        ],
    )
    briefing = RegattaBriefing(
        regatta_id="2027-viper-winter-series-1",
        regatta_name="2027 Viper Winter Series 1",
        provider="manual",
        event_url="https://www.regattanetwork.com/event/31919",
        phase="pre_regatta",
        generated_at="2026-12-08T16:30:00-05:00",
        target_date="2027-01-09",
        total_race_days=2,
        headline="2027 Viper Winter Series 1 — Pre-Regatta Briefing",
        executive_summary="Two days of racing on Sarasota Bay.",
        regatta_summary=RegattaSummary(
            regatta_name="2027 Viper Winter Series 1",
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
        tidal_current_briefing=legacy_tb,
        next_day_logistics=LogisticsChecklist(vhf_channels=["VHF Ch 72"]),
    )

    html = render_briefing_html(briefing, stem="pre_regatta")
    assert 'id="tidal-current-briefing"' not in html
    assert "Tactical Tide &amp; Current Brief" not in html
    assert "NOAA Tides &amp; Currents" not in html
    assert "pre_regatta_tides_currents.html" not in html

    md = render_briefing_markdown(briefing)
    assert "Tactical Tide & Current Brief" not in md

    out_dir = tmp_path / "briefings"
    outputs = write_briefing_outputs(briefing, out_dir, "pre_regatta")
    assert "tides_currents_html" not in outputs
    assert not (out_dir / "pre_regatta_tides_currents.html").exists()
