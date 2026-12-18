import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pymupdf
import pytest

from src.agent.briefing_agent import MorningBriefingAgent
from src.agent.env import load_dotenv_file
from src.agent.progress import ProgressReporter
from src.briefing.scheduler import (
    BriefingRequest,
    briefing_filename_stem,
    build_full_schedule,
    max_completed_races_through_day,
    resolve_auto_briefing,
    results_cutoff_day,
)
from src.models.briefing import (
    CourseDiagramRef,
    CourseInfo,
    CourseMark,
    DivisionStandingSummary,
    EventPageMetadata,
    FleetSummary,
    LogisticsChecklist,
    RaceDaySchedule,
    RegattaBriefing,
    RegattaBriefingSynthesis,
    RegattaSummary,
    ResultsExtractionResult,
    TacticalTideCurrentAnalysis,
    TidalCurrentBriefing,
    VenueLocation,
    WeatherBriefing,
    WeatherTimelineStep,
)
from src.models.regatta import (
    EventDocument,
    RegattaExtractionResult,
    RegattaInput,
    load_regattas_from_csv,
)
from src.providers.base import RegattaProvider
from src.providers.registry import get_provider, list_supported_providers, register_provider
from src.providers.yachtscoring import parse_yachtscoring_overview_html
from src.render.briefing_renderer import (
    COURSE_PAGE_FILENAME,
    render_briefing_html,
    render_briefing_markdown,
    write_briefing_outputs,
    write_course_diagrams_page,
    write_master_hub,
)
from src.tools.coordinates import (
    _build_geocode_fallback_queries,
    extract_coordinates_from_text,
    geocode_venue,
    parse_ddm_to_decimal,
    parse_dms_to_decimal,
)
from src.tools.discover import parse_event_documents_from_html
from src.tools.documents import extract_course_diagram_images
from src.tools.fleet import (
    filter_fleet_entries_for_briefing,
    parse_yachtscoring_scratch_sheet_html,
)
from src.tools.results import (
    filter_results_for_briefing,
    load_results_from_directory,
    parse_results_markdown_file,
)


def test_extended_csv_columns_and_provider_validation(tmp_path: Path):
    csv_file = tmp_path / "regattas.csv"
    csv_file.write_text(
        "regatta_id,name,provider,url,boat_class,boat_name\n"
        "50577,2026/2027 AYC Frostbite Series 1,yachtscoring,,J/105,Patriot\n"
        "rn-2026-fall,Fall Regatta,regattanetwork,https://www.regattanetwork.com/event/29000,PHRF,\n",
        encoding="utf-8",
    )

    regattas = load_regattas_from_csv(csv_file)
    assert len(regattas) == 2

    assert regattas[0].provider == "yachtscoring"
    assert regattas[0].boat_class == "J/105"
    assert regattas[0].boat_name == "Patriot"
    assert regattas[0].url is None

    # Non-YachtScoring providers allow non-numeric IDs
    assert regattas[1].regatta_id == "rn-2026-fall"
    assert regattas[1].provider == "regattanetwork"
    assert regattas[1].url == "https://www.regattanetwork.com/event/29000"
    assert regattas[1].boat_class == "PHRF"
    assert regattas[1].boat_name is None


def test_provider_registry():
    assert "yachtscoring" in list_supported_providers()
    provider = get_provider("yachtscoring")
    assert provider.provider_name == "yachtscoring"

    with pytest.raises(ValueError, match="Unsupported regatta provider"):
        get_provider("unknown_platform")


def test_coordinate_normalization_and_extraction():
    assert parse_ddm_to_decimal(38, 58.42, "N") == pytest.approx(38.973667, abs=1e-5)
    assert parse_ddm_to_decimal(76, 28.87, "W") == pytest.approx(-76.481167, abs=1e-5)
    assert parse_dms_to_decimal(38, 58, 25.2, "N") == pytest.approx(38.973667, abs=1e-5)
    assert parse_dms_to_decimal(76, 28, 52.2, "W") == pytest.approx(-76.481167, abs=1e-5)

    text = (
        "Mark A (Severn River) is located near 38° 58.42' N, 076° 28.87' W.\n"
        "Alternate Drop Mark: 38° 57' 30.0\" N / 76° 27' 15.0\" W.\n"
        "Rendezvous Point: 38.9750, -76.4800.\n"
    )
    matches = extract_coordinates_from_text(text)
    assert len(matches) == 3
    coords = {(round(m.latitude, 4), round(m.longitude, 4)) for m in matches}
    assert (38.9737, -76.4812) in coords
    assert (38.9583, -76.4542) in coords
    assert (38.9750, -76.4800) in coords


def test_geocode_venue_with_mock_http_and_cache(tmp_path: Path):
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(
            200,
            json=[
                {
                    "lat": "38.9737123",
                    "lon": "-76.4811456",
                    "display_name": "Annapolis Yacht Club, Annapolis, MD, USA",
                }
            ],
        )

    transport = httpx.MockTransport(handler)
    cache_path = tmp_path / ".geocode_cache.json"

    with httpx.Client(transport=transport) as client:
        v1 = geocode_venue("Annapolis Yacht Club, Annapolis, MD", cache_path=cache_path, http_client=client)
        assert v1.latitude == pytest.approx(38.973712, abs=1e-6)
        assert v1.longitude == pytest.approx(-76.481146, abs=1e-6)
        assert v1.coordinate_source == "geocoded"
        assert calls["count"] == 1

        # Second lookup should hit cache without another HTTP request
        v2 = geocode_venue("Annapolis Yacht Club, Annapolis, MD", cache_path=cache_path, http_client=client)
        assert v2.latitude == v1.latitude
        assert calls["count"] == 1


def test_geocode_venue_progressive_fallback_and_offline_cache(tmp_path: Path):
    verbose_query = (
        "Sarasota Sailing Squadron, City of Sarasota, Sarasota County, Florida, 34236, United States"
    )
    candidates = _build_geocode_fallback_queries(verbose_query, allow_broad_fallback=True)
    assert candidates == [
        verbose_query,
        "Sarasota Sailing Squadron, Sarasota, Florida",
        "Sarasota Sailing Squadron, Florida",
        "Sarasota, Florida",
    ]
    # Narrow landmark mode must NOT drop the leading POI name to city/state
    narrow_candidates = _build_geocode_fallback_queries(verbose_query, allow_broad_fallback=False)
    assert "Sarasota, Florida" not in narrow_candidates
    assert narrow_candidates[-1] == "Sarasota Sailing Squadron, Florida"

    # Never collapse a 2-part city/state query down to a bare state
    assert _build_geocode_fallback_queries("Sarasota, Florida", allow_broad_fallback=True) == [
        "Sarasota, Florida"
    ]

    # Street-address preservation
    addr_candidates = _build_geocode_fallback_queries(
        "Sarasota Sailing Squadron, 1717 Ken Thompson Pkwy, Sarasota, FL 34236",
        allow_broad_fallback=True,
    )
    assert "1717 Ken Thompson Pkwy, Sarasota, FL" in addr_candidates
    assert "Sarasota, FL" in addr_candidates

    # Mock Nominatim returning [] for verbose/POI queries and a hit on "Sarasota, Florida"
    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params.get("q", "")
        seen_queries.append(q)
        if q == "Sarasota, Florida":
            return httpx.Response(
                200,
                json=[
                    {
                        "lat": "27.336581",
                        "lon": "-82.530855",
                        "display_name": "Sarasota, Sarasota County, Florida, United States",
                    }
                ],
            )
        return httpx.Response(200, json=[])

    cache_path = tmp_path / ".geocode_cache.json"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        # Strict landmark mode must remain unresolved instead of snapping to city center
        strict = geocode_venue(
            verbose_query,
            cache_path=cache_path,
            http_client=client,
            allow_broad_fallback=False,
        )
        assert strict.coordinate_source == "unresolved"

        # Default venue mode falls back to "Sarasota, Florida" and caches both keys
        seen_queries.clear()
        v1 = geocode_venue(verbose_query, cache_path=cache_path, http_client=client)
        assert v1.coordinate_source == "geocoded"
        assert v1.latitude == pytest.approx(27.336581, abs=1e-6)
        assert v1.longitude == pytest.approx(-82.530855, abs=1e-6)
        assert seen_queries[-1] == "Sarasota, Florida"

        # Second call with the exact same verbose query hits cache immediately (0 HTTP calls)
        seen_queries.clear()
        v2 = geocode_venue(verbose_query, cache_path=cache_path, http_client=client)
        assert v2.latitude == v1.latitude
        assert seen_queries == []

    # Offline fallback: if HTTP fails on a new verbose query, still resolve from cached "sarasota, florida"
    offline_calls = {"count": 0}

    def offline_handler(request: httpx.Request) -> httpx.Response:
        offline_calls["count"] += 1
        raise httpx.ConnectError("offline")

    new_verbose = "Another Club, City of Sarasota, Sarasota County, Florida, 34236, United States"
    with httpx.Client(transport=httpx.MockTransport(offline_handler)) as offline_client:
        v_offline = geocode_venue(new_verbose, cache_path=cache_path, http_client=offline_client)
        assert v_offline.coordinate_source == "geocoded"
        assert v_offline.latitude == pytest.approx(27.336581, abs=1e-6)
        # Only 1 failed HTTP attempt before falling back to local cache
        assert offline_calls["count"] == 1
        # Must NOT cache under the unverified verbose key after a transport error
        saved_cache = json.loads(cache_path.read_text(encoding="utf-8"))
        assert new_verbose.lower() not in saved_cache


def test_resolve_venue_coordinates_clears_stale_failure_warnings(tmp_path: Path, monkeypatch):
    from src.agent.briefing_agent import BriefingToolContext

    regatta = RegattaInput(
        regatta_id="2027-viper-winter-series-1",
        name="2027 Viper Winter Series 1",
        provider="manual",
    )
    regatta_dir = tmp_path / "2027-viper-winter-series-1"
    regatta_dir.mkdir()
    ctx = BriefingToolContext(
        regatta=regatta,
        provider=get_provider("manual"),
        regatta_dir=regatta_dir,
        progress=ProgressReporter(quiet=True),
    )

    def fake_geocode(query: str, cache_path=None, http_client=None, **kwargs):
        if "Unknown" in query:
            return VenueLocation(venue_name=query, city_region=query, coordinate_source="unresolved")
        return VenueLocation(
            venue_name=query,
            city_region="Sarasota, Sarasota County, Florida, United States",
            latitude=27.336581,
            longitude=-82.530855,
            coordinate_source="geocoded",
        )

    monkeypatch.setattr("src.agent.briefing_agent.geocode_venue", fake_geocode)

    ctx.resolve_venue_coordinates("Unknown Yacht Club")
    assert any("Could not resolve decimal coordinates" in w for w in ctx.warnings)

    ctx.resolve_venue_coordinates("Sarasota, Florida")
    assert ctx._resolved_coords == (27.336581, -82.530855)
    assert not any("Could not resolve decimal coordinates" in w for w in ctx.warnings)


def test_parse_race_extract_markdown_and_filtering(tmp_path: Path):
    md_file = tmp_path / "50568_J105.md"
    md_file.write_text(
        "# J/105\n\n"
        "|  | Bow # | Sail Number | Boat Name | Boat Type | Owner/Skipper | Total | R 1 | R 2 | R 3 | TO |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| 1. |  | USA 242 | Patriot | J/105, | Ray Wulff | 4.0 | 1.0 | 3.0 |  | [3.0] |\n"
        "| 2. |  | USA 102 | Syndicate | J/105, | Michael Ward | 6.0 | 4.0 | 2.0 |  | [4.0] |\n",
        encoding="utf-8",
    )

    div = parse_results_markdown_file(md_file)
    assert div.division == "J/105"
    assert div.boats_count == 2
    assert div.races_completed == 2  # R 3 is blank
    assert div.rows[0]["Pos"] == "1."
    assert div.rows[0]["Boat Name"] == "Patriot"

    extracted = load_results_from_directory("50568", tmp_path)
    assert len(extracted.divisions) == 1
    assert not extracted.warnings

    summary = filter_results_for_briefing(extracted, division_filter="J105", boat_name="Syndicate")
    assert summary["divisions_returned"] == 1
    assert len(summary["divisions"][0]["highlighted_boat_rows"]) == 1
    assert summary["divisions"][0]["highlighted_boat_rows"][0]["Boat Name"] == "Syndicate"


def test_multiday_scheduler_lifecycle():
    tz = timezone(timedelta(hours=-5))
    race_days = [
        RaceDaySchedule(day_number=1, date="2026-11-15", day_of_week="Sunday", first_warning_time="12:00 EST", scheduled_races=2),
        RaceDaySchedule(day_number=2, date="2026-11-22", day_of_week="Sunday", first_warning_time="12:00 EST", scheduled_races=2),
        RaceDaySchedule(day_number=3, date="2026-11-29", day_of_week="Sunday", first_warning_time="12:00 EST", scheduled_races=2),
    ]

    # 5 days before start -> pre_regatta
    r_pre = resolve_auto_briefing(race_days, as_of=datetime(2026, 11, 10, 9, 0, tzinfo=tz))
    assert r_pre.phase == "pre_regatta"
    assert briefing_filename_stem(r_pre) == "pre_regatta"

    # Eve of Day 1 -> pre_day Day 1
    r_eve = resolve_auto_briefing(race_days, as_of=datetime(2026, 11, 14, 18, 0, tzinfo=tz))
    assert r_eve.phase == "pre_day"
    assert r_eve.day_number == 1
    assert briefing_filename_stem(r_eve) == "day_01_2026-11-15_pre_day"

    # Race Day 1 morning -> pre_day Day 1
    r_morn = resolve_auto_briefing(race_days, as_of=datetime(2026, 11, 15, 8, 30, tzinfo=tz))
    assert r_morn.phase == "pre_day"
    assert r_morn.day_number == 1

    # Race Day 1 late afternoon -> end_of_day Day 1
    r_eod = resolve_auto_briefing(race_days, as_of=datetime(2026, 11, 15, 16, 30, tzinfo=tz))
    assert r_eod.phase == "end_of_day"
    assert r_eod.day_number == 1
    assert briefing_filename_stem(r_eod) == "day_01_2026-11-15_end_of_day"

    # Between Week 1 and Week 2 -> pre_day Day 2
    r_between = resolve_auto_briefing(race_days, as_of=datetime(2026, 11, 20, 14, 0, tzinfo=tz))
    assert r_between.phase == "pre_day"
    assert r_between.day_number == 2
    assert r_between.target_date == "2026-11-22"

    # After final day -> end_of_day Day 3
    r_after = resolve_auto_briefing(race_days, as_of=datetime(2026, 12, 1, 10, 0, tzinfo=tz))
    assert r_after.phase == "end_of_day"
    assert r_after.day_number == 3

    # Full schedule: 1 pre_regatta + 2 per day = 7 total briefings
    full = build_full_schedule(race_days)
    assert len(full) == 7
    assert [req.phase for req in full] == [
        "pre_regatta",
        "pre_day",
        "end_of_day",
        "pre_day",
        "end_of_day",
        "pre_day",
        "end_of_day",
    ]


def test_dotenv_loader_supports_export_prefix(tmp_path: Path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text('export TEST_BRIEFING_KEY="secret123"\nPLAIN_KEY=abc\n', encoding="utf-8")
    monkeypatch.delenv("TEST_BRIEFING_KEY", raising=False)
    monkeypatch.delenv("PLAIN_KEY", raising=False)

    loaded = load_dotenv_file(env_file)
    assert loaded["TEST_BRIEFING_KEY"] == "secret123"
    assert loaded["PLAIN_KEY"] == "abc"


def test_parse_yachtscoring_overview_html():
    html = """
    <html>
      <head><title>2026/2027 AYC Frostbite Series 1</title></head>
      <body>
        <h1>2026/2027 AYC Frostbite Series 1</h1>
        <h2>Annapolis Yacht Club - Annapolis, MD</h2>
        <p>SI Amendment 1 posted before 1100 on race day.</p>
      </body>
    </html>
    """
    meta = parse_yachtscoring_overview_html(html, "50577", "https://www.yachtscoring.com/emenu.cfm?eID=50577")
    assert meta.page_title == "2026/2027 AYC Frostbite Series 1"
    assert "Annapolis Yacht Club" in meta.raw_header_text
    assert any("Amendment" in n for n in meta.notices)


class _StubProvider(RegattaProvider):
    provider_name = "yachtscoring"

    def __init__(self, md_path: Path, results_dir: Path):
        self._md_path = md_path
        self._results_dir = results_dir

    def event_url(self, regatta: RegattaInput) -> str:
        return f"https://www.yachtscoring.com/emenu.cfm?eID={regatta.regatta_id}"

    def fetch_event_overview(self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False) -> EventPageMetadata:
        return EventPageMetadata(
            provider="yachtscoring",
            regatta_id=regatta.regatta_id,
            event_url=self.event_url(regatta),
            page_title=regatta.name,
            raw_header_text="Annapolis Yacht Club, Annapolis, MD",
            notices=["SI Amendment 1 active"],
            scraped_at=datetime.now().astimezone().isoformat(),
        )

    def ensure_documents(self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False) -> RegattaExtractionResult:
        return RegattaExtractionResult(
            regatta=regatta,
            documents=[
                EventDocument(
                    title="Sailing Instructions",
                    safe_stem="Sailing_Instructions",
                    category="SI",
                    source_url="https://example.com/si.pdf",
                    md_path=self._md_path,
                )
            ],
        )

    def ensure_results(self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False) -> ResultsExtractionResult:
        return load_results_from_directory(regatta.regatta_id, self._results_dir)


def _sample_briefing() -> RegattaBriefing:
    return RegattaBriefing(
        regatta_id="50577",
        regatta_name="2026/2027 AYC Frostbite Series 1",
        provider="yachtscoring",
        event_url="https://www.yachtscoring.com/emenu.cfm?eID=50577",
        phase="end_of_day",
        generated_at="2026-11-15T16:30:00-05:00",
        target_date="2026-11-15",
        day_number=1,
        total_race_days=6,
        boat_class_focus="J/105",
        boat_name_focus="Patriot",
        headline="Day 1 Recap — AYC Frostbite Series 1",
        executive_summary="Two races completed on Spa Creek & Severn River with Patriot leading J/105.",
        regatta_summary=RegattaSummary(
            regatta_name="2026/2027 AYC Frostbite Series 1",
            series_or_edition="Series 1",
            start_date="2026-11-15",
            end_date="2026-12-20",
            race_days=[
                RaceDaySchedule(
                    day_number=1,
                    date="2026-11-15",
                    day_of_week="Sunday",
                    first_warning_time="12:00 EST",
                    scheduled_races=2,
                    notes="Two races; lunch between races at AYC Clubhouse.",
                )
            ],
            venue=VenueLocation(
                venue_name="Annapolis Yacht Club",
                organizing_authority="Annapolis Yacht Club",
                racing_area="Spa Creek and Severn River",
                city_region="Annapolis, Maryland, USA",
                latitude=38.9737,
                longitude=-76.4811,
                coordinate_source="document",
                timezone="America/New_York",
            ),
            eligible_classes=["J/105", "J/70", "PHRF"],
            scoring_and_discards="RRS A4 Low Point; 1 discard after 4 races.",
            official_notice_board_url="https://www.yachtscoring.com/emenu.cfm?eID=50577",
        ),
        next_day_logistics=LogisticsChecklist(
            vhf_channels=["VHF Ch 71; starting location announced at 1130."],
            check_in_and_signals=["Shore signals at AYC Clubhouse flagpole; Appendix U starts."],
            safety_and_equipment=["USCG-approved PFD mandatory at all times while racing; min 3 crew >= 100 lbs."],
            course_and_marks=["Mix of inflatable/MarkSetBot and government marks; finish between AYC 2nd deck and City Marina A-dock."],
            docking_parking_and_social=["Lunch between races at AYC Clubhouse; do not touch Yacht Basin docks."],
            penalties_and_protests=["RRS 44.3 Scoring Penalty only (10%/20%/30%); email forms to raceoffice@annapolisyc.org."],
            time_limits=["90 minutes from starting signal per class."],
            amendment_alerts=["SI Amendment 1 confirms 6 scheduled race days for Series 1."],
        ),
        action_items=[
            "Submit any Penalty Acknowledgement or protest forms by 1100 Monday via email.",
            "Monitor official notice board by 2000 Monday for hearing schedule.",
        ],
        results_recap=[
            DivisionStandingSummary(
                division="J/105",
                boats_count=2,
                races_completed=2,
                top_boats=["1. Patriot (Ray Wulff) - 4.0 pts", "2. Syndicate (Michael Ward) - 6.0 pts"],
                highlighted_boat_summary="Patriot sits 1st overall with finishes of 1, 3 (4.0 pts).",
                key_takeaways="Tight 2-point margin heading into Day 2.",
            )
        ],
        post_race_deadlines=["Protest & Penalty Acknowledgement deadline: 1100 on Monday, Nov 16 via raceoffice@annapolisyc.org."],
        next_day_preview="Day 2 is Sunday, Nov 22 with VHF 71 starting area call at 1130 and 1200 first warning.",
    )


def test_agent_function_calling_and_structured_output(tmp_path: Path):
    md_path = tmp_path / "Sailing_Instructions.md"
    md_path.write_text(
        "Annapolis Yacht Club, Spa Creek. Mark coordinates: 38° 58.42' N, 076° 28.87' W. VHF 71. First warning 1200.",
        encoding="utf-8",
    )
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "50577_J105.md").write_text(
        "# J/105\n\n|  | Boat Name | Total | R 1 | R 2 |\n| --- | --- | --- | --- | --- |\n| 1. | Patriot | 4.0 | 1.0 | 3.0 |\n",
        encoding="utf-8",
    )

    sample = _sample_briefing()
    call_counter = {"n": 0}
    captured_configs = []

    class _FakeModels:
        def generate_content(self, *, model, contents, config):
            call_counter["n"] += 1
            captured_configs.append(config)
            if call_counter["n"] == 1:
                # Stage 1, Turn 1: model issues 3 function calls
                return SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(name="get_regatta_overview", args={}),
                        SimpleNamespace(name="get_event_documents", args={}),
                        SimpleNamespace(name="get_race_results", args={"division_filter": "J/105"}),
                    ],
                    candidates=[SimpleNamespace(content={"role": "model", "parts": []})],
                    text="",
                )
            if call_counter["n"] == 2:
                # Stage 1, Turn 2: model resolves coordinates
                return SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(
                            name="resolve_venue_coordinates",
                            args={"venue_query": "Annapolis Yacht Club, Annapolis, MD"},
                        )
                    ],
                    candidates=[SimpleNamespace(content={"role": "model", "parts": []})],
                    text="",
                )
            if call_counter["n"] == 3:
                # Stage 1, Turn 3: model finishes research notes
                return SimpleNamespace(
                    function_calls=[],
                    candidates=[],
                    text="Grounded research notes complete with VHF 71, coordinates 38.973667, -76.481167, and J/105 standings.",
                )
            # Stage 2: Structured Output response
            return SimpleNamespace(
                parsed=sample,
                text=sample.model_dump_json(),
            )

    fake_client = SimpleNamespace(models=_FakeModels())
    agent = MorningBriefingAgent(model="gemini-3.8-flash", client=fake_client)
    regatta = RegattaInput(
        regatta_id="50577",
        name="2026/2027 AYC Frostbite Series 1",
        boat_class="J/105",
        boat_name="Patriot",
    )
    provider = _StubProvider(md_path, results_dir)
    req = BriefingRequest(
        phase="end_of_day",
        target_date="2026-11-15",
        day_number=1,
        total_race_days=6,
        reason="Test EOD",
    )

    briefing = agent.generate_briefing(regatta, provider, tmp_path / "regatta_50577", req)

    assert call_counter["n"] == 4
    # Verify Stage 2 used slim structured output schema
    assert captured_configs[-1].response_mime_type == "application/json"
    assert captured_configs[-1].response_schema is RegattaBriefingSynthesis
    # Verify generated_at carries explicit timezone offset
    parsed_ts = datetime.fromisoformat(briefing.generated_at)
    assert parsed_ts.tzinfo is not None
    # Verify audit trail includes all grounded tool sources
    assert any("saved HTML cumulative results" in s for s in briefing.sources_used)
    assert any("Sailing Instructions" in s for s in briefing.sources_used)
    assert any("Coordinates extracted directly" in s for s in briefing.sources_used)


def test_renderer_outputs_markdown_json_html_and_hubs(tmp_path: Path):
    briefing = _sample_briefing()
    regatta_dir = tmp_path / "50577_20262027_AYC_Frostbite_Series_1"
    briefings_dir = regatta_dir / "briefings"

    paths = write_briefing_outputs(briefing, briefings_dir, stem="day_01_2026-11-15_end_of_day")
    master_hub = write_master_hub(tmp_path)

    assert paths["json"].exists()
    assert paths["md"].exists()
    assert paths["html"].exists()
    assert paths["hub"].exists()
    assert master_hub.exists()

    # Validate JSON roundtrip
    loaded = RegattaBriefing.model_validate_json(paths["json"].read_text(encoding="utf-8"))
    assert loaded.regatta_id == "50577"

    # Validate Markdown essentials (end_of_day omits Course/Marks/Diagrams and Race Logistics)
    md = paths["md"].read_text(encoding="utf-8")
    assert "## Race Day Summary" in md
    assert "## Executive Summary" not in md
    assert "## Course, Marks & Diagrams" not in md
    assert "## Race Logistics" not in md
    assert "38.97370, -76.48110" in md
    assert "Patriot" in md

    # Validate standalone HTML essentials (embedded CSS, map link, checklist, phase badge)
    html = paths["html"].read_text(encoding="utf-8")
    assert "<h2>Race Day Summary</h2>" in html
    assert "Executive Summary" not in html
    assert "Course, Marks &amp; Diagrams" not in html
    assert "Race Logistics for Planning" not in html
    assert "<style>" in html
    assert "openstreetmap.org/?mlat=38.9737" in html
    assert "briefing-checklist" in html
    assert "phase-end_of_day" in html
    assert "Day 1 Recap" in html

    hub_html = paths["hub"].read_text(encoding="utf-8")
    assert "day_01_2026-11-15_end_of_day.html" in hub_html

    master_html = master_hub.read_text(encoding="utf-8")
    assert "50577_20262027_AYC_Frostbite_Series_1/briefings/index.html" in master_html


def test_progress_reporter_timing_summary():
    prog = ProgressReporter(quiet=True)
    prog.record_timing("stage1_llm", 4.25)
    prog.record_timing("tools", 0.35)
    prog.record_timing("stage2_llm", 6.10)
    prog.record_timing("render", 0.05)

    summary = prog.format_timing_summary()
    assert "Stage 1 LLM: 4.2s" in summary or "Stage 1 LLM: 4.3s" in summary
    assert "Tools: 0.3s" in summary or "Tools: 0.4s" in summary
    assert "Stage 2 JSON: 6.1s" in summary


def test_agent_streaming_stage2_and_503_failover(tmp_path: Path):
    md_path = tmp_path / "Sailing_Instructions.md"
    md_path.write_text("Annapolis Yacht Club. 38° 58.42' N, 076° 28.87' W. VHF 71.", encoding="utf-8")
    results_dir = tmp_path / "results"
    results_dir.mkdir()

    sample = _sample_briefing()
    sample_json = sample.model_dump_json()
    mid = len(sample_json) // 2
    models_called: list[str] = []

    class _StreamingFailoverModels:
        def generate_content(self, *, model, contents, config):
            models_called.append(f"gen:{model}")
            if model == "gemini-3.8-flash":
                raise RuntimeError("503 UNAVAILABLE: high demand")
            return SimpleNamespace(function_calls=[], candidates=[], text="Research complete.")

        def generate_content_stream(self, *, model, contents, config):
            models_called.append(f"stream:{model}")
            yield SimpleNamespace(text=sample_json[:mid])
            yield SimpleNamespace(text=sample_json[mid:])

    fake_client = SimpleNamespace(models=_StreamingFailoverModels())
    agent = MorningBriefingAgent(model="gemini-3.8-flash", client=fake_client)
    regatta = RegattaInput(regatta_id="50577", name="2026/2027 AYC Frostbite Series 1")
    provider = _StubProvider(md_path, results_dir)
    req = BriefingRequest(phase="pre_regatta", target_date="2026-11-15", reason="Test stream")
    prog = ProgressReporter(quiet=True)

    briefing = agent.generate_briefing(regatta, provider, tmp_path / "r50577", req, progress=prog)

    assert briefing.regatta_id == "50577"
    assert models_called[0] == "gen:gemini-3.8-flash"
    # Failover switched self.model to gemini-3.5-flash (first fallback) and streamed with it
    assert any(c.startswith("gen:gemini-3.5-flash") for c in models_called)
    assert any(c.startswith("stream:gemini-3.5-flash") for c in models_called)
    assert prog.timings.get("stage1_llm", 0.0) >= 0.0
    assert prog.timings.get("stage2_llm", 0.0) >= 0.0


def test_workspace_regattas_csv_has_j105_class_focus():
    csv_path = Path(__file__).resolve().parent.parent / "regattas.csv"
    regattas = load_regattas_from_csv(csv_path)
    assert len(regattas) >= 1
    assert regattas[0].regatta_id == "50577"
    assert regattas[0].boat_class == "J/105"


def test_class_focus_strict_results_filtering_and_prompts(tmp_path: Path):
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "50577_J105.md").write_text(
        "# J/105\n\n|  | Boat Name | Total | R 1 |\n| --- | --- | --- | --- |\n| 1. | Patriot | 1.0 | 1.0 |\n",
        encoding="utf-8",
    )
    (results_dir / "50577_Sonars.md").write_text(
        "# Sonars\n\n|  | Boat Name | Total | R 1 |\n| --- | --- | --- | --- |\n| 1. | Sonar - AYC | 1.0 | 1.0 |\n",
        encoding="utf-8",
    )

    extracted = load_results_from_directory("50577", results_dir)
    assert len(extracted.divisions) == 2

    # Matches regardless of case, slash, or space
    for query in ("j/105", "J/105", "J 105", "J105"):
        filtered = filter_results_for_briefing(extracted, division_filter=query)
        assert filtered["divisions_returned"] == 1
        assert filtered["divisions"][0]["division"] == "J/105"

    # Unmatched class returns empty list + warning instead of leaking unrelated divisions
    unmatched = filter_results_for_briefing(extracted, division_filter="Melges 24")
    assert unmatched["divisions_returned"] == 0
    assert any("No results division matched" in w for w in unmatched["warnings"])

    # Verify Stage 1 and Stage 2 prompts include strict class focus directives
    md_path = tmp_path / "SI.md"
    md_path.write_text("J/105 Fleet 3 Level 3C. VHF 71.", encoding="utf-8")
    sample = _sample_briefing()
    captured = {"stage1_sys": "", "stage2_prompt": ""}

    class _CaptureModels:
        def generate_content(self, *, model, contents, config):
            captured["stage1_sys"] = config.system_instruction or ""
            return SimpleNamespace(function_calls=[], candidates=[], text="Notes.")

        def generate_content_stream(self, *, model, contents, config):
            captured["stage2_prompt"] = str(contents)
            yield SimpleNamespace(text=sample.model_dump_json())

    agent = MorningBriefingAgent(model="gemini-3.6-flash", client=SimpleNamespace(models=_CaptureModels()))
    regatta = RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105")
    provider = _StubProvider(md_path, results_dir)
    req = BriefingRequest(phase="pre_day", target_date="2026-11-22", day_number=2, reason="Test class focus")

    briefing = agent.generate_briefing(regatta, provider, tmp_path / "r50577", req)
    assert briefing.boat_class_focus == "J/105"
    assert "DESIGNATED BOAT CLASS: J/105" in captured["stage1_sys"]
    assert "DESIGNATED CLASS FOCUS: `J/105`" in captured["stage2_prompt"]


def test_causal_results_rules_across_phases_and_days(tmp_path: Path):
    race_days = [
        RaceDaySchedule(day_number=1, date="2026-11-15", day_of_week="Sunday", scheduled_races=2),
        RaceDaySchedule(day_number=2, date="2026-11-22", day_of_week="Sunday", scheduled_races=2),
        RaceDaySchedule(day_number=3, date="2026-11-29", day_of_week="Sunday", scheduled_races=2),
    ]

    # Pre-regatta & Day 1 pre_day: 0 completed days allowed
    assert results_cutoff_day(BriefingRequest(phase="pre_regatta")) == 0
    assert results_cutoff_day(BriefingRequest(phase="pre_day", day_number=1, target_date="2026-11-15")) == 0

    # Day 2 pre_day: Day 1 only (max 2 races)
    d2_pre_cutoff = results_cutoff_day(BriefingRequest(phase="pre_day", day_number=2, target_date="2026-11-22"))
    assert d2_pre_cutoff == 1
    assert max_completed_races_through_day(race_days, d2_pre_cutoff) == 2

    # Day 1 end_of_day: Day 1 only (max 2 races)
    d1_eod_cutoff = results_cutoff_day(BriefingRequest(phase="end_of_day", day_number=1, target_date="2026-11-15"))
    assert d1_eod_cutoff == 1
    assert max_completed_races_through_day(race_days, d1_eod_cutoff) == 2

    # Day 2 end_of_day: Days 1 & 2 (max 4 races)
    d2_eod_cutoff = results_cutoff_day(BriefingRequest(phase="end_of_day", day_number=2, target_date="2026-11-22"))
    assert d2_eod_cutoff == 2
    assert max_completed_races_through_day(race_days, d2_eod_cutoff) == 4

    # Verify results slicing strips future races (R 3, R 4) & full-series Total/TO when capped to Day 1 (max_races=2)
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "50577_J105.md").write_text(
        "# J/105\n\n"
        "|  | Boat Name | Total | R 1 | R 2 | R 3 | R 4 | TO |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| 1. | Patriot | 8.0 | 1.0 | 2.0 | 4.0 | 1.0 | [4.0] |\n",
        encoding="utf-8",
    )
    extracted = load_results_from_directory("50577", results_dir)

    day1_sliced = filter_results_for_briefing(extracted, division_filter="J/105", max_races=2, through_day=1)
    div1 = day1_sliced["divisions"][0]
    assert div1["races_completed"] == 2
    assert "R 1" in div1["headers"] and "R 2" in div1["headers"]
    assert "R 3" not in div1["headers"] and "R 4" not in div1["headers"]
    assert "Total" not in div1["headers"] and "TO" not in div1["headers"]

    # Day 2 end_of_day (max_races=4) keeps all 4 races and official Total intact
    day2_full = filter_results_for_briefing(extracted, division_filter="J/105", max_races=4, through_day=2)
    div2 = day2_full["divisions"][0]
    assert div2["races_completed"] == 4
    assert "R 4" in div2["headers"] and "Total" in div2["headers"]

    # Verify pre_regatta and Day 1 pre_day do NOT expose get_race_results and force results_recap == []
    md_path = tmp_path / "SI.md"
    md_path.write_text("Annapolis Yacht Club. VHF 71.", encoding="utf-8")
    sample_with_results = _sample_briefing()
    assert len(sample_with_results.results_recap) == 1

    for req in (
        BriefingRequest(phase="pre_regatta", target_date="2026-11-15"),
        BriefingRequest(phase="pre_day", day_number=1, target_date="2026-11-15"),
    ):
        tool_names_seen: list[str] = []

        class _PreRaceModels:
            def generate_content(self, *, model, contents, config):
                for t in config.tools or []:
                    for fd in t.function_declarations or []:
                        tool_names_seen.append(fd.name)
                return SimpleNamespace(function_calls=[], candidates=[], text="Pre-race notes.")

            def generate_content_stream(self, *, model, contents, config):
                yield SimpleNamespace(text=sample_with_results.model_dump_json())

        agent = MorningBriefingAgent(model="gemini-3.6-flash", client=SimpleNamespace(models=_PreRaceModels()))
        regatta = RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105")
        provider = _StubProvider(md_path, results_dir)

        briefing = agent.generate_briefing(regatta, provider, tmp_path / "r50577", req, race_days=race_days)
        assert "get_race_results" not in tool_names_seen
        assert briefing.results_recap == []


def test_scratch_sheet_parsing_and_class_filtering():
    html = """
    <html><body>
      <table>
        <tr><th colspan="4">Initial Starting Sequence</th></tr>
        <tr><td colspan="4">Racing Area: Frostbite Series 1</td></tr>
        <tr><td>1</td><td>ORC 1</td><td>ORC</td><td></td></tr>
        <tr><td>2</td><td>J/105</td><td>One Design</td><td></td></tr>
      </table>
      <table>
        <tr>
          <th></th><th>Bow</th><th>Sail Number</th><th>Yacht Name</th>
          <th>Owner/Skipper</th><th>Yacht Club</th><th>Home Port</th>
          <th>Yacht Type</th><th>Length</th><th>Rating</th>
        </tr>
        <tr><td colspan="10">Racing Area: Frostbite Series 1</td></tr>
        <tr><td>ORC 1</td><td>APH</td></tr>
        <tr><td>1.</td><td></td><td>USA 68722</td><td>Moxie</td><td>Patrick Hylant</td><td>EYC</td><td>Severna Park, MD</td><td>J 122e</td><td>40 Ft</td><td>546.8</td></tr>
        <tr><td>J/105</td><td>Rating</td></tr>
        <tr><td>1.</td><td></td><td>251</td><td>BREAKAWAY</td><td>Richard Hinds</td><td>Annapolis YC</td><td>Washington, DC</td><td>J105</td><td>34.5 Ft</td><td></td></tr>
        <tr><td>2.</td><td></td><td>USA 242</td><td>Patriot</td><td>Ray Wulff</td><td>AYC</td><td>Annapolis, MD</td><td>J/105</td><td>34.5 Ft</td><td></td></tr>
      </table>
    </body></html>
    """
    fleet = parse_yachtscoring_scratch_sheet_html(
        html, "50577", "https://www.yachtscoring.com/event_scratch_sheet/50577"
    )
    assert len(fleet.starting_sequence) == 2
    assert fleet.starting_sequence[1].division == "J/105"
    assert len(fleet.divisions) == 2

    filtered = filter_fleet_entries_for_briefing(fleet, division_filter="j/105", boat_name="Patriot")
    assert filtered["total_regatta_boats"] == 3
    assert len(filtered["divisions"]) == 1
    assert filtered["divisions"][0]["division"] == "J/105"
    assert filtered["divisions"][0]["boats_count"] == 2
    assert filtered["starting_sequence_for_class"][0]["start_number"] == "2"
    assert len(filtered["highlighted_boat_entries"]) == 1
    assert filtered["highlighted_boat_entries"][0]["boat_name"] == "Patriot"
    assert filtered["highlighted_boat_entries"][0]["sail_number"] == "USA 242"
    assert [e["sail_number"] for e in filtered["divisions"][0]["entries"]] == ["251", "USA 242"]


def test_scratch_sheet_mixed_one_design_class_filtering():
    html = """
    <html><body>
      <table>
        <tr>
          <th></th><th>Bow</th><th>Sail Number</th><th>Yacht Name</th>
          <th>Owner/Skipper</th><th>Yacht Club</th><th>Home Port</th>
          <th>Yacht Type</th><th>Length</th><th>Rating</th>
        </tr>
        <tr><td colspan="10">Racing Area: Block Island Race Week</td></tr>
        <tr><td>ORC W/L</td><td>APH</td></tr>
        <tr><td>1.</td><td></td><td>USA 111</td><td>Pravda 2</td><td>Edward Kaye</td><td>EYC</td><td>Marblehead, MA</td><td>J 111</td><td>36.5 Ft</td><td></td></tr>
        <tr><td>One Design</td><td>Rating</td></tr>
        <tr><td>1.</td><td></td><td>USA 98</td><td>Arbitrade</td><td>Bruce Stone</td><td>StFYC</td><td>Reno, NV</td><td>J/105</td><td>34.5 Ft</td><td></td></tr>
        <tr><td>2.</td><td></td><td>USA 629</td><td>Kestrel</td><td>Chuck McCarthy</td><td>HHC</td><td>Manhasset, NY</td><td>J 105</td><td>34.5 Ft</td><td></td></tr>
        <tr><td>3.</td><td></td><td>USA 67</td><td>MAYHEM</td><td>Doug Stryker</td><td>EYC / AYC</td><td>Crownsville, MD</td><td>J105</td><td>34.5 Ft</td><td></td></tr>
        <tr><td>4.</td><td>12</td><td></td><td>BowOnly105</td><td>Test Skipper</td><td>AYC</td><td>Annapolis, MD</td><td>J/105</td><td>34.5 Ft</td><td></td></tr>
        <tr><td>5.</td><td></td><td>USA 303</td><td>Velvet Hammer</td><td>Kristen &amp; Brian Robinson</td><td>AYC &amp; EYC</td><td>Annapolis, MD</td><td>J/105</td><td>34.5 Ft</td><td></td></tr>
        <tr><td>6.</td><td></td><td>USA 44007</td><td>Beagle</td><td>Willets Meyer</td><td>NYYC</td><td>Oyster Bay, NY</td><td>J/44</td><td>44.9 Ft</td><td></td></tr>
        <tr><td>7.</td><td></td><td>USA 16</td><td>Fireball</td><td>Bill Baxter</td><td>RYC</td><td>Stamford, CT</td><td>J/111</td><td>36.5 Ft</td><td></td></tr>
      </table>
    </body></html>
    """
    fleet = parse_yachtscoring_scratch_sheet_html(
        html, "2027-BIRW", "https://www.yachtscoring.com/emenu/50901"
    )
    assert len(fleet.divisions) == 2
    od_div = next(d for d in fleet.divisions if d.division == "One Design")
    assert od_div.boats_count == 7
    # Sail Number takes precedence over empty Bow, with Bow fallback when Sail Number is blank
    sail_by_boat = {e.boat_name: e.sail_number for e in od_div.entries}
    assert sail_by_boat["Velvet Hammer"] == "USA 303"
    assert sail_by_boat["BowOnly105"] == "12"

    # Filtering for J/105 extracts all J/105 spellings (J/105, J 105, J105) from One Design
    j105 = filter_fleet_entries_for_briefing(fleet, division_filter="J/105", boat_name="Velvet Hammer")
    assert j105["warnings"] == []
    assert j105["total_regatta_boats"] == 8
    assert len(j105["divisions"]) == 1
    assert j105["divisions"][0]["division"] == "One Design — J/105"
    assert j105["divisions"][0]["boats_count"] == 5
    assert [e["boat_name"] for e in j105["divisions"][0]["entries"]] == [
        "Arbitrade",
        "Kestrel",
        "MAYHEM",
        "BowOnly105",
        "Velvet Hammer",
    ]
    assert len(j105["highlighted_boat_entries"]) == 1
    assert j105["highlighted_boat_entries"][0]["sail_number"] == "USA 303"

    # Multi-division boat_type disambiguation: prefers One Design over ORC W/L when no boat_name
    j111_od = filter_fleet_entries_for_briefing(fleet, division_filter="J/111")
    assert len(j111_od["divisions"]) == 1
    assert j111_od["divisions"][0]["division"] == "One Design — J/111"
    assert [e["boat_name"] for e in j111_od["divisions"][0]["entries"]] == ["Fireball"]

    # When boat_name is in ORC W/L, picks the division containing that boat
    j111_orc = filter_fleet_entries_for_briefing(fleet, division_filter="J/111", boat_name="Pravda 2")
    assert len(j111_orc["divisions"]) == 1
    assert j111_orc["divisions"][0]["division"] == "ORC W/L — J/111"
    assert [e["boat_name"] for e in j111_orc["divisions"][0]["entries"]] == ["Pravda 2"]

    # Numeric prefix collision protection: J/10 must not match J/105
    j10 = filter_fleet_entries_for_briefing(fleet, division_filter="J/10")
    assert j10["divisions"] == []
    assert j10["warnings"]


def test_flat_html_table_narrow_and_mixed_class_spellings():
    from src.models.briefing import BoatEntry, FleetDivisionEntries, FleetEntriesResult

    # 3-column flat HTML table with no rank prefix and mixed J/105 spellings
    narrow_html = """
    <html><body>
      <table>
        <tr><th>Sail Number</th><th>Boat Name</th><th>Class</th></tr>
        <tr><td>USA 98</td><td>Arbitrade</td><td>J105</td></tr>
        <tr><td>USA 629</td><td>Kestrel</td><td>J 105</td></tr>
        <tr><td>USA 303</td><td>Velvet Hammer</td><td>J/105</td></tr>
        <tr><td>USA 44007</td><td>Beagle</td><td>J/44</td></tr>
      </table>
    </body></html>
    """
    fleet = parse_yachtscoring_scratch_sheet_html(narrow_html, "flat-html", "https://example.org/entries")
    assert len(fleet.divisions) == 2
    j105_div = next(d for d in fleet.divisions if d.division == "J/105")
    assert j105_div.boats_count == 3
    assert [e.boat_name for e in j105_div.entries] == ["Arbitrade", "Kestrel", "Velvet Hammer"]
    assert [e.sail_number for e in j105_div.entries] == ["USA 98", "USA 629", "USA 303"]

    filtered = filter_fleet_entries_for_briefing(fleet, division_filter="J/105", boat_name="Velvet Hammer")
    assert len(filtered["divisions"]) == 1
    assert filtered["divisions"][0]["division"] == "J/105"
    assert filtered["divisions"][0]["boats_count"] == 3
    assert len(filtered["highlighted_boat_entries"]) == 1

    # 2-column compact flat HTML table ('Boat' | 'Class')
    two_col_html = """
    <html><body>
      <table>
        <tr><th>Boat</th><th>Class</th></tr>
        <tr><td>Velvet Hammer</td><td>J/105</td></tr>
        <tr><td>MAYHEM</td><td>J105</td></tr>
      </table>
    </body></html>
    """
    fleet2 = parse_yachtscoring_scratch_sheet_html(two_col_html, "flat-2col", "https://example.org/2col")
    assert len(fleet2.divisions) == 1
    assert fleet2.divisions[0].division == "J/105"
    assert fleet2.divisions[0].boats_count == 2

    # Pre-built FleetEntriesResult (e.g., from JSON) with split equivalent divisions merges them on filter,
    # while distinct divisions (ORC 1, ORC 2) stay separate.
    unmerged = FleetEntriesResult(
        regatta_id="json-test",
        provider="manual",
        divisions=[
            FleetDivisionEntries(division="J105", boats_count=1, entries=[BoatEntry(boat_name="MAYHEM")]),
            FleetDivisionEntries(division="J/105", boats_count=1, entries=[BoatEntry(boat_name="Velvet Hammer")]),
            FleetDivisionEntries(division="J 105", boats_count=1, entries=[BoatEntry(boat_name="Kestrel")]),
            FleetDivisionEntries(division="ORC 1", boats_count=1, entries=[BoatEntry(boat_name="Moxie")]),
            FleetDivisionEntries(division="ORC 2", boats_count=1, entries=[BoatEntry(boat_name="Aremorica")]),
        ],
    )
    merged_j105 = filter_fleet_entries_for_briefing(unmerged, division_filter="J/105")
    assert len(merged_j105["divisions"]) == 1
    assert merged_j105["divisions"][0]["division"] == "J/105"
    assert merged_j105["divisions"][0]["boats_count"] == 3

    orc_both = filter_fleet_entries_for_briefing(unmerged, division_filter="ORC")
    assert [d["division"] for d in orc_both["divisions"]] == ["ORC 1", "ORC 2"]


def test_discover_extra_event_documents_and_render_course_diagrams(tmp_path: Path):
    menu_html = """
    <html><body>
      <a href="https://ys-uploads-prod2.s3.us-west-1.amazonaws.com/event_documents/50577/nor.pdf">Notice of Race</a>
    </body></html>
    """
    docs_html = """
    <html><body>
      <a href="https://ys-uploads-prod2.s3.us-west-1.amazonaws.com/event_documents/50577/courses.pdf">SI Attachment B - Courses</a>
      <a href="https://ys-uploads-prod2.s3.us-west-1.amazonaws.com/event_documents/50577/diagrams.pdf">SI Attachment B - Course Diagrams (Graphics)</a>
    </body></html>
    """
    docs = parse_event_documents_from_html(menu_html, "50577", extra_html_pages=[docs_html])
    assert len(docs) == 3
    assert any("Course Diagrams" in d.title for d in docs)

    # Create a 2-page sample course diagram PDF and extract PNGs
    pdf_path = tmp_path / "pdf" / "SI_Attachment_B_-_Course_Diagrams_Graphics.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf = pymupdf.open()
    for i in range(2):
        page = pdf.new_page()
        page.insert_text((72, 72), f"Course Diagram Page {i + 1}")
    pdf.save(str(pdf_path))
    pdf.close()

    diag_doc = EventDocument(
        title="SI Attachment B - Course Diagrams (Graphics)",
        safe_stem="SI_Attachment_B_-_Course_Diagrams_Graphics",
        category="OTHER",
        source_url="https://example.com/diagrams.pdf",
        pdf_path=pdf_path,
    )
    refs = extract_course_diagram_images([diag_doc], tmp_path / "images")
    assert len(refs) == 2
    assert refs[0].image_path == "../images/SI_Attachment_B_-_Course_Diagrams_Graphics_page_1.png"
    assert (tmp_path / "images" / "SI_Attachment_B_-_Course_Diagrams_Graphics_page_1.png").exists()
    assert (tmp_path / "images" / "SI_Attachment_B_-_Course_Diagrams_Graphics_page_2.png").exists()


def test_renderer_renders_fleet_summary_and_course_marks_and_diagrams(tmp_path: Path):
    briefing = _sample_briefing()
    briefing.phase = "pre_regatta"
    briefing.results_recap = []
    briefing.fleet_summary = FleetSummary(
        class_name="J/105",
        total_boats_entered=17,
        start_sequence_note="Start #2 (One Design), following ORC 1.",
        fleet_overview="Competitive 17-boat Annapolis J/105 fleet with strong AYC & EYC representation.",
        entered_boats=[
            "USA 242 — Patriot (Ray Wulff, AYC)",
            "251 — BREAKAWAY (Richard Hinds, Annapolis YC)",
        ],
    )
    briefing.course_info = CourseInfo(
        course_area="Spa Creek and Severn River",
        course_selection_procedure="Announced on VHF 71 and starboard whiteboard prior to warning.",
        marks_list=[
            CourseMark(
                mark_id="Mark A",
                description="Orange inflatable / MarkSetBot",
                location_or_coordinates="Severn River windward",
                rounding_note="Leave to port",
            )
        ],
        course_descriptions=["Course 1: Start -> Mark A -> Finish (Spa Creek)"],
        diagram_images=[
            CourseDiagramRef(
                title="SI Attachment B - Course Diagrams (Page 1)",
                image_path="../images/course_page_1.png",
                source_document="SI Attachment B - Course Diagrams (Graphics)",
                caption="Windward-leeward and river finish layout.",
            )
        ],
    )

    md = render_briefing_markdown(briefing)
    assert "## Regatta Summary" in md
    assert "## Entered Fleet Summary — J/105" in md
    assert "Start #2 (One Design)" in md
    assert "USA 242 — Patriot" in md
    assert "## Course, Marks & Diagrams" in md
    assert "| Mark A | Orange inflatable / MarkSetBot |" in md
    assert "![SI Attachment B - Course Diagrams (Page 1)](../images/course_page_1.png)" in md

    html = render_briefing_html(briefing, stem="pre_regatta")
    assert "<h2>Regatta Summary</h2>" in html
    assert "Entered Fleet Summary" in html
    assert "17 boats entered" in html
    assert "USA 242 — Patriot" in html
    assert "Course, Marks &amp; Diagrams" in html
    assert "../images/course_page_1.png" in html
    assert "Mark A" in html


def test_pre_day_replaces_fleet_summary_with_previous_day_summary(tmp_path: Path):
    briefing = _sample_briefing()
    briefing.phase = "pre_day"
    briefing.day_number = 2
    briefing.target_date = "2026-11-22"
    briefing.executive_summary = "Day 2 features two races on Spa Creek with J/105 warning at 12:05 PM."
    briefing.previous_day_summary = "On Day 1 (Nov 15), J/105 completed two races with Patriot leading on 4.0 pts."
    briefing.fleet_summary = FleetSummary(
        class_name="J/105",
        total_boats_entered=17,
        entered_boats=["USA 242 — Patriot"],
    )

    md = render_briefing_markdown(briefing)
    assert "## Race Day Summary" in md
    assert "## Previous Day Summary" in md
    assert "On Day 1 (Nov 15)" in md
    assert "## Entered Fleet Summary" not in md
    assert "## Standings & Race Results Recap" not in md

    html = render_briefing_html(briefing, stem="day_02_2026-11-22_pre_day")
    assert "<h2>Race Day Summary</h2>" in html
    assert "<h2>Previous Day Summary</h2>" in html
    assert "Entered Fleet Summary" not in html
    assert "Standings &amp; Race Results Recap" not in html

    # Verify agent deterministically strips fleet_summary on pre_day and hides get_fleet_entries tool
    md_path = tmp_path / "SI.md"
    md_path.write_text("Annapolis Yacht Club. VHF 71.", encoding="utf-8")
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    tool_names: list[str] = []

    class _PreDayModels:
        def generate_content(self, *, model, contents, config):
            for t in config.tools or []:
                for fd in t.function_declarations or []:
                    tool_names.append(fd.name)
            return SimpleNamespace(function_calls=[], candidates=[], text="Pre-day notes.")

        def generate_content_stream(self, *, model, contents, config):
            yield SimpleNamespace(text=briefing.model_dump_json())

    agent = MorningBriefingAgent(model="gemini-3.6-flash", client=SimpleNamespace(models=_PreDayModels()))
    regatta = RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105")
    provider = _StubProvider(md_path, results_dir)
    req = BriefingRequest(phase="pre_day", day_number=2, target_date="2026-11-22", reason="Day 2 pre-race")

    out = agent.generate_briefing(regatta, provider, tmp_path / "r50577", req)
    assert "get_fleet_entries" not in tool_names
    assert out.fleet_summary is None
    assert "On Day 1" in out.previous_day_summary

    # Day 1 pre_day clears previous_day_summary too
    req_d1 = BriefingRequest(phase="pre_day", day_number=1, target_date="2026-11-15", reason="Day 1 pre-race")
    out_d1 = agent.generate_briefing(regatta, provider, tmp_path / "r50577", req_d1)
    assert out_d1.fleet_summary is None
    assert out_d1.previous_day_summary == ""
    assert out_d1.results_recap == []


def test_end_of_day_omits_course_diagrams_and_race_logistics(tmp_path: Path):
    briefing = _sample_briefing()
    briefing.phase = "end_of_day"
    briefing.course_info = CourseInfo(
        course_area="Severn River",
        marks_list=[CourseMark(mark_id="Mark A", description="Orange inflatable")],
        course_descriptions=["Course 1: Start -> Mark A -> Finish"],
        diagram_images=[CourseDiagramRef(title="Diagram 1", image_path="../images/d1.png")],
    )

    # Renderer omits Course, Marks & Diagrams and Race Logistics on end_of_day
    md = render_briefing_markdown(briefing)
    assert "## Course, Marks & Diagrams" not in md
    assert "## Race Logistics" not in md
    assert "## Standings & Race Results Recap" in md
    assert "## Post-Race Deadlines" in md

    html = render_briefing_html(briefing, stem="day_01_2026-11-15_end_of_day")
    assert "Course, Marks &amp; Diagrams" not in html
    assert "Race Logistics for Planning" not in html
    assert "Standings &amp; Race Results Recap" in html
    assert "Post-Race Deadlines" in html

    # Agent hides get_course_diagrams tool and strips course_info + planning logistics on end_of_day
    md_path = tmp_path / "SI.md"
    md_path.write_text("Annapolis Yacht Club. VHF 71.", encoding="utf-8")
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    tool_names: list[str] = []

    class _EodModels:
        def generate_content(self, *, model, contents, config):
            for t in config.tools or []:
                for fd in t.function_declarations or []:
                    tool_names.append(fd.name)
            return SimpleNamespace(function_calls=[], candidates=[], text="EOD notes.")

        def generate_content_stream(self, *, model, contents, config):
            yield SimpleNamespace(text=briefing.model_dump_json())

    agent = MorningBriefingAgent(model="gemini-3.6-flash", client=SimpleNamespace(models=_EodModels()))
    regatta = RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105")
    provider = _StubProvider(md_path, results_dir)
    req = BriefingRequest(phase="end_of_day", day_number=1, target_date="2026-11-15", reason="Day 1 EOD")

    out = agent.generate_briefing(regatta, provider, tmp_path / "r50577", req)
    assert "get_course_diagrams" not in tool_names
    assert out.course_info is None
    assert out.next_day_logistics.vhf_channels == []
    assert out.next_day_logistics.safety_and_equipment == []
    assert out.next_day_logistics.course_and_marks == []
    assert out.next_day_logistics.amendment_alerts == ["SI Amendment 1 confirms 6 scheduled race days for Series 1."]


def test_pre_day_two_page_html_split_order_links_and_course_reuse(tmp_path: Path):
    briefings_dir = tmp_path / "50577_test" / "briefings"
    briefing = _sample_briefing()
    briefing.phase = "pre_day"
    briefing.day_number = 2
    briefing.target_date = "2026-11-22"
    briefing.previous_day_summary = "Day 1 completed two races with Patriot leading J/105."
    briefing.weather_briefing = WeatherBriefing(
        target_date="2026-11-22",
        forecast_context="Race Day 2 Forecast (2026-11-22)",
        first_warning_time="12:00 EST",
        fetched_at="2026-11-22T08:00:00-05:00",
        headline_summary="NW 10-14 kt.",
        wind_range_kts="10.0–14.0 kt",
        dominant_wind_dir="NW (315°)",
        temp_range_f="46°F–50°F",
        timeline=[
            WeatherTimelineStep(
                timestamp="2026-11-22T12:00:00-05:00",
                local_time_label="12:00 EST",
                wind_speed_kts=12.0,
                wind_deg=315,
                wind_cardinal="NW",
                temp_f=48.0,
                temp_c=8.9,
            )
        ],
    )
    briefing.tidal_current_briefing = TidalCurrentBriefing(
        query_lat=38.9737,
        query_lon=-76.4811,
        race_date="2026-11-22",
        window_start="2026-11-22T09:00:00-05:00",
        window_end="2026-11-22T16:30:00-05:00",
        fetched_at="2026-11-22T08:00:00-05:00",
        tactical_analysis=TacticalTideCurrentAnalysis(
            race_window_timeline="Falling tide toward low at 14:30 EST."
        ),
    )
    briefing.course_info = CourseInfo(
        course_area="Spa Creek and Severn River",
        course_selection_procedure="Announced on VHF 71 at 11:30 EST.",
        marks_list=[
            CourseMark(
                mark_id="Mark 13",
                description="Green Can 13",
                location_or_coordinates="Severn River",
                rounding_note="Starboard rounding",
            )
        ],
        course_descriptions=["Course A: Start -> 13s -> Finish"],
        diagram_images=[
            CourseDiagramRef(
                title="Course Diagram Page 1",
                image_path="../images/course_page_1.png",
                caption="Severn River layout",
            )
        ],
    )

    briefing.post_race_deadlines = ["Protest time limit is 18:00 EST."]
    briefing.data_warnings = ["Verify VHF channel before leaving the dock."]

    # First pre_day render creates Page 1 + Page 2 (courses_marks_diagrams.html)
    paths_d2 = write_briefing_outputs(briefing, briefings_dir, stem="day_02_2026-11-22_pre_day")
    assert "courses_html" in paths_d2
    course_page = paths_d2["courses_html"]
    assert course_page.name == COURSE_PAGE_FILENAME
    assert course_page.exists()

    p1_html = paths_d2["html"].read_text(encoding="utf-8")
    p2_html = course_page.read_text(encoding="utf-8")

    # Page 1 links to Page 2 and omits inline Course, Marks & Diagrams card
    assert f"{COURSE_PAGE_FILENAME}?from=day_02_2026-11-22_pre_day.html" in p1_html
    assert "<h2>Course, Marks &amp; Diagrams</h2>" not in p1_html
    assert "Mark 13" not in p1_html

    # Exact Page 1 section ordering
    expected_p1_order = [
        "<h2>Race Day Summary</h2>",
        "<h3>Active Amendment Alerts</h3>",
        "Race Day 2 Forecast (2026-11-22)",
        "Tactical Tide &amp; Current Brief",
        "<h2>Previous Day Summary</h2>",
        "<h2>Racer Action Checklist</h2>",
        "<h2>Next-Day Preview &amp; Lookahead</h2>",
        "<h2>Race Logistics for Planning</h2>",
        "<h2>Multi-Day Racing Schedule</h2>",
        "<h3>Post-Race Deadlines &amp; Filing Windows</h3>",
        "<h3>Data &amp; Source Warnings</h3>",
    ]
    positions = [p1_html.index(marker) for marker in expected_p1_order]
    assert positions == sorted(positions), f"Unexpected pre_day Page 1 order: {positions}"

    # Page 2 contains Course, Marks & Diagrams, amendment alerts, fingerprint, and link back to Page 1
    assert "<h2>Course, Marks &amp; Diagrams</h2>" in p2_html
    assert "Mark 13" in p2_html
    assert "../images/course_page_1.png" in p2_html
    assert "SI Amendment 1 confirms 6 scheduled race days" in p2_html
    assert "day_02_2026-11-22_pre_day.html" in p2_html
    assert "data-back-briefing" in p2_html
    assert "<!-- course-fingerprint:" in p2_html

    # Hub includes Courses & Marks (P2) link for pre_day
    hub_html = paths_d2["hub"].read_text(encoding="utf-8")
    assert f"{COURSE_PAGE_FILENAME}?from=day_02_2026-11-22_pre_day.html" in hub_html

    # Re-rendering Day 3 pre_day with unchanged courses & amendments REUSES Page 2 untouched
    briefing_d3 = briefing.model_copy(deep=True)
    briefing_d3.day_number = 3
    briefing_d3.target_date = "2026-11-29"
    briefing_d3.generated_at = "2026-11-29T08:00:00-05:00"
    p2_before = course_page.read_text(encoding="utf-8")
    _, reused_d3 = write_course_diagrams_page(
        briefing_d3, briefings_dir, default_back_href="day_03_2026-11-29_pre_day.html"
    )
    assert reused_d3 is True
    assert course_page.read_text(encoding="utf-8") == p2_before

    # Adding a new course amendment invalidates fingerprint and regenerates Page 2
    briefing_d3.next_day_logistics.amendment_alerts.append("SI Amendment 3: Mark 13 moved 0.2 nm north.")
    _, reused_after_amend = write_course_diagrams_page(
        briefing_d3, briefings_dir, default_back_href="day_03_2026-11-29_pre_day.html"
    )
    assert reused_after_amend is False
    p2_after = course_page.read_text(encoding="utf-8")
    assert "SI Amendment 3: Mark 13 moved 0.2 nm north." in p2_after
    assert p2_after != p2_before


def test_yachtscoring_saved_html_results_with_throwout_and_no_scraping(tmp_path: Path):
    import os
    from src.tools.results import extract_yachtscoring_results_from_html, filter_results_for_briefing

    results_dir = tmp_path / "results"
    results_dir.mkdir()

    # Empty dir + debug HTML only -> returns clear instruction warning without attempting Playwright
    (results_dir / "event_50577_debug.html").write_text("<html><body></body></html>", encoding="utf-8")
    empty_res = extract_yachtscoring_results_from_html("50577", results_dir, refresh=True)
    assert empty_res.divisions == []
    assert any("Save" in w or "save the page as HTML" in w for w in empty_res.warnings)

    # Pre-existing stale 3-race MD file
    stale_md = results_dir / "50577_J105.md"
    stale_md.write_text(
        "# J/105\n\n|  | Boat Name | Total | R 1 | R 2 | R 3 |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| 1. | Patriot | 5.0 | 1.0 | 1.0 | 3.0 |\n",
        encoding="utf-8",
    )
    os.utime(stale_md, (1700000000, 1700000000))

    # Drop a newer browser-saved YachtScoring HTML file with 5 races and "T O" throwout column
    saved_html = results_dir / "Preliminary Cumulative Results - YachtScoring.com.html"
    saved_html.write_text(
        """<html><body><table>
        <tr>
          <th></th><th>Bow #</th><th>Sail Number</th><th>Boat Name</th><th>Boat Type</th>
          <th>Owner/Skipper</th><th>Total</th><th>R 1</th><th>R 2</th><th>R 3</th><th>R 4</th><th>R 5</th><th>T O</th>
        </tr>
        <tr><td colspan="13">Division: One Design</td></tr>
        <tr><td colspan="13">J/105</td></tr>
        <tr>
          <td>1.</td><td></td><td>USA 242</td><td>Patriot</td><td>J 105,</td>
          <td>Ray Wulff</td><td>4.0</td><td>1.0</td><td>1.0</td><td>3.0</td><td>1.0</td><td>1.0</td><td>[3.0]</td>
        </tr>
        <tr>
          <td>2.</td><td></td><td>USA 322</td><td>Juggernaut</td><td>J/105,</td>
          <td>Kyle Bollhorst</td><td>8.0</td><td>3.0</td><td>2.0</td><td>1.0</td><td>6.0</td><td>2.0</td><td>[6.0]</td>
        </tr>
        <tr>
          <td>3.</td><td></td><td>USA 303</td><td>Velvet Hammer</td><td>J/105,</td>
          <td>Brian Robinson</td><td>11.0</td><td>2.0</td><td>5.0</td><td>2.0</td><td>2.0</td><td>15.0/ DNF</td><td>[15.0]</td>
        </tr>
        </table></body></html>""",
        encoding="utf-8",
    )

    # Even with refresh=False, newer saved HTML automatically replaces stale 3-race MD
    res = extract_yachtscoring_results_from_html("50577", results_dir, refresh=False)
    assert len(res.divisions) == 1
    j105 = res.divisions[0]
    assert j105.division == "J/105"
    assert j105.races_completed == 5
    assert "TO" in j105.headers
    assert "T O" not in j105.headers
    assert j105.rows[0]["Total"] == "4.0" and j105.rows[0]["TO"] == "[3.0]"
    assert j105.rows[2]["Boat Name"] == "Velvet Hammer"
    assert j105.rows[2]["Total"] == "11.0" and j105.rows[2]["R 5"] == "15.0/ DNF" and j105.rows[2]["TO"] == "[15.0]"

    # Written MD file reflects all 5 races + normalized TO column
    written_md = (results_dir / "50577_J105.md").read_text(encoding="utf-8")
    assert "| R 4 | R 5 | TO |" in written_md
    assert "[15.0]" in written_md

    # Slicing to max_races=3 strips R 4, R 5, Total, Pos, AND TO so future throwouts never leak
    sliced = filter_results_for_briefing(res, division_filter="J/105", max_races=3, through_day=2)
    div_sliced = sliced["divisions"][0]
    assert div_sliced["races_completed"] == 3
    assert "R 4" not in div_sliced["headers"]
    assert "R 5" not in div_sliced["headers"]
    assert "TO" not in div_sliced["headers"]
    assert "Total" not in div_sliced["headers"]


def test_select_regattas_shared_only_and_cli_validation(tmp_path: Path):
    from src.morning_briefing import main as mb_main, select_regattas_for_run

    rows = [
        RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name="Velvet Hammer"),
        RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name="Dragonfly"),
        RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class=None, boat_name=None),
        RegattaInput(regatta_id="viper-1", name="Viper Winter", provider="manual", boat_class="Viper", boat_name=None),
    ]

    # --shared-only with --regatta-id selects ONLY the blank-boat row for 50577
    sel = select_regattas_for_run(rows, regatta_id="50577", shared_only=True)
    assert len(sel) == 1
    assert sel[0].regatta_id == "50577"
    assert sel[0].boat_name is None
    assert sel[0].boat_class is None

    # --shared-only across all regattas selects both blank-boat rows
    sel_all = select_regattas_for_run(rows, shared_only=True)
    assert [r.regatta_id for r in sel_all] == ["50577", "viper-1"]

    # CLI rejects --shared-only combined with --boat-name
    csv_path = tmp_path / "regattas.csv"
    csv_path.write_text(
        "regatta_id,name,provider,url,boat_class,boat_name\n"
        "50577,AYC Frostbite,yachtscoring,,,\n",
        encoding="utf-8",
    )
    rc = mb_main(["--input", str(csv_path), "--shared-only", "--boat-name", "Dragonfly"])
    assert rc == 1


def test_yachtscoring_refresh_falls_back_to_cached_docs_and_preserves_manifest(
    tmp_path: Path, monkeypatch
):
    from src.providers.yachtscoring import YachtScoringProvider

    regatta = RegattaInput(
        regatta_id="50577",
        name="2026/2027 AYC Frostbite Series 1",
        provider="yachtscoring",
    )
    regatta_dir = tmp_path / regatta.slug
    md_dir = regatta_dir / "md"
    md_dir.mkdir(parents=True)
    nor_md = md_dir / "Notice_of_Race.md"
    nor_md.write_text(
        '---\n'
        'regatta_id: "50577"\n'
        'document_title: "Notice of Race"\n'
        'category: "NOR"\n'
        'source_url: "https://example.com/nor.pdf"\n'
        '---\n\nSeries 1: November 15 - December 20, 2026.\n',
        encoding="utf-8",
    )
    manifest_path = regatta_dir / "index.md"
    original_manifest = "# 2026/2027 AYC Frostbite Series 1\n\n| Notice of Race | `NOR` |\n"
    manifest_path.write_text(original_manifest, encoding="utf-8")

    # Simulate live YachtScoring scrape returning 0 PDFs during --refresh
    monkeypatch.setattr("src.get_regatta_details.discover_event_documents", lambda _eid: [])

    provider = YachtScoringProvider()
    result = provider.ensure_documents(regatta, regatta_dir, refresh=True)

    assert len(result.documents) == 1
    assert result.documents[0].title == "Notice of Race"
    assert any("fell back" in err.lower() for err in result.errors)
    # Existing manifest with cached docs must NOT be clobbered with "No event documents found."
    assert manifest_path.read_text(encoding="utf-8") == original_manifest


def test_extract_schedule_ignores_empty_cache_and_never_clobbers_valid_schedule(tmp_path: Path):
    from types import SimpleNamespace
    from src.models.briefing import RegattaScheduleExtraction

    regatta = RegattaInput(
        regatta_id="50577",
        name="2026/2027 AYC Frostbite Series 1",
        provider="yachtscoring",
    )
    regatta_dir = tmp_path / regatta.slug
    regatta_dir.mkdir(parents=True)
    schedule_path = regatta_dir / "schedule.json"

    # 1. Poisoned empty schedule.json on disk must NOT be returned as a cache hit when refresh=False
    empty_sched = RegattaScheduleExtraction(regatta_name=regatta.name, race_days=[])
    schedule_path.write_text(empty_sched.model_dump_json(indent=2), encoding="utf-8")

    valid_sched = RegattaScheduleExtraction(
        regatta_name=regatta.name,
        start_date="2026-11-15",
        end_date="2026-12-20",
        timezone="America/New_York",
        race_days=[
            RaceDaySchedule(
                day_number=4,
                date="2026-12-06",
                day_of_week="Sunday",
                first_warning_time="12:00 EST",
                scheduled_races=2,
            )
        ],
    )

    responses = iter(
        [
            SimpleNamespace(parsed=valid_sched, text=valid_sched.model_dump_json()),
            SimpleNamespace(parsed=empty_sched, text=empty_sched.model_dump_json()),
        ]
    )

    class _StubModels:
        def generate_content(self, **_kwargs):
            return next(responses)

    stub_client = SimpleNamespace(models=_StubModels())
    agent = MorningBriefingAgent(client=stub_client)
    si_md = regatta_dir / "Sailing_Instructions.md"
    si_md.write_text("Series 1: Sundays Nov 15 - Dec 20, 2026. First warning 1200.\n", encoding="utf-8")
    provider = _StubProvider(si_md, regatta_dir / "results")

    extracted = agent.extract_schedule(regatta, provider, regatta_dir, refresh=False)
    assert len(extracted.race_days) == 1
    assert extracted.race_days[0].date == "2026-12-06"

    # 2. A refresh=True call that yields 0 race days must keep the existing valid schedule.json
    preserved = agent.extract_schedule(regatta, provider, regatta_dir, refresh=True)
    assert len(preserved.race_days) == 1
    assert preserved.race_days[0].date == "2026-12-06"
    on_disk = RegattaScheduleExtraction.model_validate(
        json.loads(schedule_path.read_text(encoding="utf-8"))
    )
    assert len(on_disk.race_days) == 1
    assert on_disk.race_days[0].date == "2026-12-06"


def test_validate_briefing_request_blocks_unstarted_and_mismatched_end_of_day():
    from src.briefing.scheduler import resolve_explicit_request, validate_briefing_request

    viper_days = [
        RaceDaySchedule(day_number=1, date="2027-01-09", day_of_week="Saturday", first_warning_time="12:00"),
        RaceDaySchedule(day_number=2, date="2027-01-10", day_of_week="Sunday", first_warning_time="10:00"),
    ]
    now_dec = datetime(2026, 12, 8, 15, 0, tzinfo=timezone(timedelta(hours=-5)))

    # Day 3 on a 2-day regatta -> rejected
    req_day3 = resolve_explicit_request("end_of_day", viper_days, target_date="2026-11-29", day_number=3)
    reason_day3 = validate_briefing_request(req_day3, viper_days, as_of=now_dec)
    assert reason_day3 is not None and "Day 3" in reason_day3

    # Unscheduled date (Nov 29 on a Jan 9-10 regatta) -> rejected
    req_wrong_date = resolve_explicit_request("end_of_day", viper_days, target_date="2026-11-29", day_number=1)
    reason_wrong_date = validate_briefing_request(req_wrong_date, viper_days, as_of=now_dec)
    assert reason_wrong_date is not None and "not a scheduled race day" in reason_wrong_date

    # Future Day 1 end_of_day before Jan 9, 2027 -> rejected
    req_future_eod = resolve_explicit_request("end_of_day", viper_days, day_number=1)
    reason_future = validate_briefing_request(req_future_eod, viper_days, as_of=now_dec)
    assert reason_future is not None and "future race date" in reason_future

    # pre_day for future Day 1 and pre_regatta -> allowed
    req_future_pre = resolve_explicit_request("pre_day", viper_days, day_number=1)
    assert validate_briefing_request(req_future_pre, viper_days, as_of=now_dec) is None
    req_prereg = resolve_explicit_request("pre_regatta", viper_days)
    assert validate_briefing_request(req_prereg, viper_days, as_of=now_dec) is None

    # end_of_day on or after Day 1 -> allowed
    now_jan9 = datetime(2027, 1, 9, 17, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert validate_briefing_request(req_future_eod, viper_days, as_of=now_jan9) is None








