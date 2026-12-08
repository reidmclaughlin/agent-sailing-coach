import json
from datetime import datetime
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from rich.console import Console

from src.agent.briefing_agent import (
    MorningBriefingAgent,
    _load_same_day_pre_race_plan,
    _lookup_prior_races_completed,
)
from src.briefing.scheduler import BriefingRequest
from src.models.briefing import (
    BoatSetupBriefing,
    BoatToWatch,
    CompetitorFeedbackSection,
    DivisionStandingSummary,
    EventPageMetadata,
    LogisticsChecklist,
    PlanExecutionReview,
    ProcessGoalCheck,
    RaceDaySchedule,
    RaceImpactNote,
    RegattaBriefing,
    RegattaBriefingSynthesis,
    RegattaSummary,
    ResultsExtractionResult,
    StrategicConsiderations,
    VenueLocation,
    WeatherBriefing,
)
from src.models.regatta import EventDocument, RegattaExtractionResult, RegattaInput
from src.morning_briefing import _print_briefing_summary
from src.providers.base import RegattaProvider
from src.render.briefing_renderer import (
    render_briefing_html,
    render_briefing_markdown,
    write_briefing_outputs,
)
from src.tools.results import (
    filter_results_for_briefing,
    load_results_from_directory,
    parse_results_markdown_file,
)


_DAY3_J105_MD = """# J/105

| Pos | Bow # | Sail Number | Boat Name | Boat Type | Owner/Skipper | Total | R 1 | R 2 | R 3 | R 4 | R 5 | TO |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1. |  | USA 242 | Patriot | J 105, | Ray Wulff | 4.0 | 1.0 | 1.0 | 3.0 | 1.0 | 1.0 | [3.0] |
| 2. |  | USA 322 | Juggernaut | J/105, | Kyle Bollhorst | 8.0 | 3.0 | 2.0 | 1.0 | 6.0 | 2.0 | [6.0] |
| 3. |  | USA 303 | Velvet Hammer | J/105, | Brian Robinson | 11.0 | 2.0 | 5.0 | 2.0 | 2.0 | 15.0/ DNF | [15.0] |
| 4. |  | 517 | Rocket J Squirrel | J105, | Steve Adams Dotty Holoubek | 21.0 | 5.0 | 9.0 | 10.0 | 4.0 | 3.0 | [10.0] |
| 5. |  | 527 | Firebrand | J 105, | Jon Slabaugh | 24.0 | 7.0 | 6.0 | 5.0 | 7.0 | 6.0 | [7.0] |
| 6. |  | USA 343 | Dragonfly | J/105, | Jamie Gregory | 25.0 | 10.0 | 3.0 | 4.0 | 12.0 | 8.0 | [12.0] |
| 7. |  | USA 523 | Santas Reign, Dear | J 105, | Donald Santa | 25.0 | 4.0 | 4.0 | 12.0 | 14.0 | 5.0 | [14.0] |
| 8. |  | 407 | Chessie | J/105, | John Kircher | 29.0 | 8.0 | 7.0 | 7.0 | 8.0 | 7.0 | [8.0] |
| 9. |  | Uni 220 | Lagniappe | J 105, | Charles Elmer | 32.0 | 11.0 | 11.0 | 8.0 | 3.0 | 10.0 | [11.0] |
| 10. |  | USA 250 | Smoke 'n Oakum | J/105, | Beth Scheidt | 34.0 | 13.0/ DNC | 12.0/ DNC | 13.0/ DNC | 5.0 | 4.0 | [13.0] |
| 11. |  | USA 136 | Family Business | J/105, | Phil Heldrich | 34.0 | 9.0 | 8.0 | 6.0 | 11.0 | 11.0 | [11.0] |
| 12. |  | 251 | BREAKAWAY | J105, | Richard Hinds | 36.0 | 6.0 | 10.0 | 11.0 | 9.0 | 12.0 | [12.0] |
| 13. |  | USA 456 | Sterling | J/105, | Alan Whitehurst | 43.0 | 12.0 | 12.0/ DNC | 13.0/ DNC | 10.0 | 9.0 | [13.0] |
| 14. |  | USA 313-L | Skimmer | J/105, | Steve van Winkle | 47.0 | 13.0/ DNC | 12.0/ DNC | 9.0 | 13.0 | 13.0 | [13.0] |
"""


def _base_briefing(phase: str = "end_of_day", boat_name: str | None = "Velvet Hammer") -> RegattaBriefing:
    return RegattaBriefing(
        regatta_id="50577",
        regatta_name="2026/2027 AYC Frostbite Series 1",
        provider="yachtscoring",
        event_url="https://www.yachtscoring.com/emenu.cfm?eID=50577",
        phase=phase,  # type: ignore[arg-type]
        generated_at="2026-11-30T14:30:00-05:00",
        target_date="2026-11-29",
        day_number=3,
        total_race_days=6,
        boat_class_focus="J/105",
        boat_name_focus=boat_name,
        headline="AYC Frostbite Series 1 Day 3",
        executive_summary="Day 3 racing on the Severn River.",
        regatta_summary=RegattaSummary(
            regatta_name="2026/2027 AYC Frostbite Series 1",
            start_date="2026-11-15",
            end_date="2026-12-20",
            race_days=[
                RaceDaySchedule(day_number=1, date="2026-11-15", day_of_week="Sunday", first_warning_time="12:00 EST", scheduled_races=2),
                RaceDaySchedule(day_number=2, date="2026-11-22", day_of_week="Sunday", first_warning_time="12:00 EST", scheduled_races=2),
                RaceDaySchedule(day_number=3, date="2026-11-29", day_of_week="Sunday", first_warning_time="12:00 EST", scheduled_races=2),
            ],
            venue=VenueLocation(
                venue_name="Annapolis Yacht Club",
                racing_area="Severn River",
                latitude=38.97396,
                longitude=-76.48529,
                coordinate_source="geocoded",
            ),
            eligible_classes=["J/105"],
        ),
        next_day_logistics=LogisticsChecklist(vhf_channels=["VHF 71"]),
        action_items=["Inspect jib sheet soft shackle."],
        results_recap=[
            DivisionStandingSummary(
                division="J/105",
                boats_count=14,
                races_completed=5,
                top_boats=[
                    "1. Patriot (Ray Wulff) — 4.0 pts",
                    "2. Juggernaut (Kyle Bollhorst) — 8.0 pts",
                    "3. Velvet Hammer (Brian Robinson) — 11.0 pts",
                ],
                highlighted_boat_summary="3rd overall with 11.0 net pts (2, 5, 2, 2, [15/DNF])." if boat_name else None,
                target_boat_day_impact=(
                    "Entered Day 3 in 3rd (9.0 pts) and held 3rd (11.0 net pts) after a strong 2nd in Race 4 "
                    "and dropping the Race 5 15.0/DNF; sits 3.0 pts behind Juggernaut and 10.0 pts ahead of Rocket J Squirrel."
                ) if boat_name else None,
                race_by_race_impact=[
                    RaceImpactNote(
                        race_label="Race 4",
                        overall_impact="Patriot won Race 4 to stretch her lead while Juggernaut slipped to 6th and Lagniappe surged to 3rd.",
                        target_boat_impact="Finished 2nd to tighten the gap to Juggernaut while solidifying 3rd overall." if boat_name else None,
                    ),
                    RaceImpactNote(
                        race_label="Race 5",
                        overall_impact="Patriot won again as the 5-race throwout activated; Rocket J Squirrel's 3rd vaulted her to 4th overall.",
                        target_boat_impact="Retired (15.0/DNF) after a winch override, immediately burning the single discard to preserve 3rd." if boat_name else None,
                    ),
                ],
                key_takeaways="Throwout activation locked Patriot in 1st and protected Velvet Hammer's podium spot.",
            )
        ],
    )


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


def test_compute_division_race_analytics_day3_velvet_hammer_dragonfly_and_lower_fleet(tmp_path: Path):
    md_path = tmp_path / "50577_J105.md"
    md_path.write_text(_DAY3_J105_MD, encoding="utf-8")
    res = load_results_from_directory("50577", tmp_path)

    # 1. Velvet Hammer (podium boat with Race 5 DNF dropped)
    vh = filter_results_for_briefing(
        res,
        division_filter="J/105",
        boat_name="Velvet Hammer",
        prior_races_completed_by_division={"J/105": 3},
    )
    ra_vh = vh["divisions"][0]["race_analytics"]
    assert ra_vh["today_race_numbers"] == [4, 5]
    assert ra_vh["today_races_source"] == "prior_briefing"
    assert ra_vh["throwout_active"] is True
    assert len(ra_vh["race_progression"]) == 5
    assert ra_vh["race_progression"][3]["is_today_race"] is True
    assert ra_vh["race_progression"][2]["is_today_race"] is False
    assert ra_vh["race_progression"][3]["podium"][0]["boat_name"] == "Patriot"
    assert ra_vh["race_progression"][4]["target_boat_race"]["status"] == "DNF"
    assert ra_vh["race_progression"][4]["target_boat_race"]["is_current_throwout"] is True

    vh_day = ra_vh["target_boat_day_summary"]
    assert vh_day["entering_rank_gross"] == 3
    assert vh_day["entering_points_gross"] == 9.0
    assert vh_day["current_pos"] == 3
    assert vh_day["current_net_points"] == 11.0
    assert vh_day["net_rank_delta_today"] == 0
    assert vh_day["dropped_race_label"] == "Race 5"
    assert vh_day["dropped_score"] == 15.0
    assert vh_day["throwout_burned"] is True
    assert vh_day["boat_ahead"]["boat_name"] == "Juggernaut"
    assert vh_day["boat_ahead"]["gap_points"] == 3.0
    assert vh_day["boat_behind"]["boat_name"] == "Rocket J Squirrel"
    assert vh_day["boat_behind"]["gap_points"] == 10.0

    # 2. Dragonfly (dropped from 4th to 6th, tied with Santas Reign, Dear)
    df = filter_results_for_briefing(
        res,
        division_filter="J/105",
        boat_name="Dragonfly",
        prior_races_completed_by_division={"J/105": 3},
    )
    ra_df = df["divisions"][0]["race_analytics"]
    df_day = ra_df["target_boat_day_summary"]
    assert df_day["entering_rank_gross"] == 4
    assert df_day["entering_points_gross"] == 17.0
    assert df_day["current_pos"] == 6
    assert df_day["net_rank_delta_today"] == -2
    assert df_day["dropped_race_label"] == "Race 4"
    assert df_day["dropped_score"] == 12.0
    assert df_day["boat_ahead"]["boat_name"] == "Firebrand"
    assert df_day["boat_ahead"]["gap_points"] == 1.0
    assert df_day["boat_behind"]["boat_name"] == "Santas Reign, Dear"
    assert df_day["boat_behind"]["tied"] is True
    assert df_day["boat_behind"]["gap_points"] == 0.0

    # In-form movers catch Rocket J Squirrel (4-3) and late-entering Smoke 'n Oakum (5-4 despite 10th overall)
    in_form_names = [m["boat_name"] for m in ra_df["boats_to_watch_candidates"]["in_form_movers"]]
    assert "Rocket J Squirrel" in in_form_names
    assert "Smoke 'n Oakum" in in_form_names

    # Per-race nearby_rival_race_results includes Dragonfly's direct rivals in Race 4 & Race 5
    r4_rivals = {r["boat_name"]: r["race_finish"] for r in ra_df["race_progression"][3]["nearby_rival_race_results"]}
    assert r4_rivals["Firebrand"] == "7.0"
    assert r4_rivals["Rocket J Squirrel"] == "4.0"
    assert r4_rivals["Santas Reign, Dear"] == "14.0"

    # 3. Boat ranked outside top 12 (Sterling, 13th) still receives nearby rivals & nearby_boat_rows
    st = filter_results_for_briefing(
        res,
        division_filter="J/105",
        boat_name="Sterling",
        max_rows_per_division=12,
        default_prior_races=0,
    )
    st_div = st["divisions"][0]
    assert st_div["race_analytics"]["today_races_source"] == "day_1"
    assert st_div["race_analytics"]["today_race_numbers"] == [1, 2, 3, 4, 5]
    nearby_names = [r["boat_name"] for r in st_div["race_analytics"]["boats_to_watch_candidates"]["nearby_rivals"]]
    assert "BREAKAWAY" in nearby_names
    assert "Skimmer" in nearby_names
    assert len(st_div["nearby_boat_rows"]) >= 2


def test_lookup_prior_races_completed_from_saved_briefings(tmp_path: Path):
    regatta_dir = tmp_path / "50577_test"
    # Day 1 -> default_prior=0
    prior_map, default_prior = _lookup_prior_races_completed(regatta_dir, day_number=1, boat_name="Velvet Hammer")
    assert prior_map == {}
    assert default_prior == 0

    # Missing briefings folder on Day 3 -> unknown
    prior_map, default_prior = _lookup_prior_races_completed(regatta_dir, day_number=3, boat_name="Velvet Hammer")
    assert prior_map == {}
    assert default_prior is None

    # Day 2 EOD JSON in boat subfolder -> exact prior count = 3
    boat_dir = regatta_dir / "briefings" / "velvet_hammer"
    boat_dir.mkdir(parents=True)
    d2_eod = _base_briefing(phase="end_of_day", boat_name="Velvet Hammer")
    d2_eod.day_number = 2
    d2_eod.results_recap[0].races_completed = 3
    (boat_dir / "day_02_2026-11-22_end_of_day.json").write_text(d2_eod.model_dump_json(), encoding="utf-8")

    prior_map, default_prior = _lookup_prior_races_completed(regatta_dir, day_number=3, boat_name="Velvet Hammer")
    assert prior_map == {"J/105": 3}
    assert default_prior is None

    # Fallback to root pre_day JSON when Day 2 EOD is absent
    regatta_dir2 = tmp_path / "50577_fallback"
    root_briefings = regatta_dir2 / "briefings"
    root_briefings.mkdir(parents=True)
    d3_pre = _base_briefing(phase="pre_day", boat_name=None)
    d3_pre.results_recap[0].races_completed = 3
    (root_briefings / "day_03_2026-11-29_pre_day.json").write_text(d3_pre.model_dump_json(), encoding="utf-8")

    prior_map2, default_prior2 = _lookup_prior_races_completed(regatta_dir2, day_number=3, boat_name="Dragonfly")
    assert prior_map2 == {"J/105": 3}
    assert default_prior2 is None


def test_agent_end_of_day_race_impact_boat_specific_and_agnostic(tmp_path: Path):
    md_path = tmp_path / "SI.md"
    md_path.write_text("Annapolis Yacht Club. VHF 71.", encoding="utf-8")
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "50577_J105.md").write_text(_DAY3_J105_MD, encoding="utf-8")

    regatta_dir = tmp_path / "r50577"
    boat_brief_dir = regatta_dir / "briefings" / "velvet_hammer"
    boat_brief_dir.mkdir(parents=True)
    d2_eod = _base_briefing(phase="end_of_day", boat_name="Velvet Hammer")
    d2_eod.day_number = 2
    d2_eod.results_recap[0].races_completed = 3
    (boat_brief_dir / "day_02_2026-11-22_end_of_day.json").write_text(d2_eod.model_dump_json(), encoding="utf-8")

    stage2_prompts: list[str] = []
    # Return a synthesis payload that ALSO tries to sneak strategic_considerations into end_of_day
    mock_brief = _base_briefing(phase="end_of_day", boat_name="Velvet Hammer")
    mock_brief.strategic_considerations = StrategicConsiderations(
        coach_overview="Should be stripped on end_of_day.",
        weather_strategy=["Should not appear."],
    )

    class _EodModels:
        def generate_content(self, *, model, contents, config):
            # Trigger get_race_results on turn 1 so race_analytics flows into Stage 2 evidence
            if len(contents) == 1:
                return SimpleNamespace(
                    function_calls=[SimpleNamespace(name="get_race_results", args={})],
                    candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
                    text="",
                )
            return SimpleNamespace(function_calls=[], candidates=[], text="EOD research summary.")

        def generate_content_stream(self, *, model, contents, config):
            stage2_prompts.append(str(contents))
            synth = RegattaBriefingSynthesis.model_validate(mock_brief.model_dump())
            yield SimpleNamespace(text=synth.model_dump_json())

    agent = MorningBriefingAgent(model="gemini-3.6-flash", client=SimpleNamespace(models=_EodModels()))
    provider = _StubProvider(md_path, results_dir)
    req = BriefingRequest(phase="end_of_day", day_number=3, target_date="2026-11-29", reason="Day 3 EOD")

    # Boat-specific EOD preserves race_by_race_impact & target_boat_day_impact, strips strategic_considerations
    regatta_vh = RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name="Velvet Hammer")
    out_vh = agent.generate_briefing(regatta_vh, provider, regatta_dir, req)
    assert out_vh.strategic_considerations is None
    assert len(out_vh.results_recap[0].race_by_race_impact) == 2
    assert out_vh.results_recap[0].race_by_race_impact[0].target_boat_impact is not None
    assert out_vh.results_recap[0].target_boat_day_impact is not None
    assert "END-OF-DAY RACE IMPACT RULE" in stage2_prompts[0]
    assert '"today_race_numbers": [4, 5]' in stage2_prompts[0]

    # Boat-agnostic EOD strips target_boat_day_impact & per-race target_boat_impact
    regatta_gen = RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name=None)
    out_gen = agent.generate_briefing(regatta_gen, provider, regatta_dir, req)
    assert out_gen.strategic_considerations is None
    assert len(out_gen.results_recap[0].race_by_race_impact) == 2
    assert out_gen.results_recap[0].target_boat_day_impact is None
    assert all(n.target_boat_impact is None for n in out_gen.results_recap[0].race_by_race_impact)


def test_agent_end_of_day_backfills_dragonfly_race_impact_without_feedback(tmp_path: Path):
    """Even with no competitor feedback and an LLM response that omits race impact fields, Dragonfly gets full Day 3 per-race & day impact."""
    md_path = tmp_path / "SI.md"
    md_path.write_text("Annapolis Yacht Club. VHF 71.", encoding="utf-8")
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "50577_J105.md").write_text(_DAY3_J105_MD, encoding="utf-8")

    regatta_dir = tmp_path / "r50577"
    root_briefings = regatta_dir / "briefings"
    root_briefings.mkdir(parents=True)
    d2_eod = _base_briefing(phase="end_of_day", boat_name=None)
    d2_eod.day_number = 2
    d2_eod.results_recap[0].races_completed = 3
    (root_briefings / "day_02_2026-11-22_end_of_day.json").write_text(d2_eod.model_dump_json(), encoding="utf-8")

    # Simulate an LLM that omits race_by_race_impact and target_boat_day_impact completely
    sparse_brief = _base_briefing(phase="end_of_day", boat_name="Dragonfly")
    sparse_brief.results_recap[0].race_by_race_impact = []
    sparse_brief.results_recap[0].target_boat_day_impact = None

    class _SparseEodModels:
        def generate_content(self, *, model, contents, config):
            if len(contents) == 1:
                return SimpleNamespace(
                    function_calls=[SimpleNamespace(name="get_race_results", args={})],
                    candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
                    text="",
                )
            return SimpleNamespace(function_calls=[], candidates=[], text="EOD summary.")

        def generate_content_stream(self, *, model, contents, config):
            synth = RegattaBriefingSynthesis.model_validate(sparse_brief.model_dump())
            yield SimpleNamespace(text=synth.model_dump_json())

    agent = MorningBriefingAgent(model="gemini-3.6-flash", client=SimpleNamespace(models=_SparseEodModels()))
    provider = _StubProvider(md_path, results_dir)
    req = BriefingRequest(phase="end_of_day", day_number=3, target_date="2026-11-29", reason="Day 3 EOD")
    regatta_df = RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name="Dragonfly")

    out_df = agent.generate_briefing(regatta_df, provider, regatta_dir, req)
    div = out_df.results_recap[0]
    assert div.target_boat_day_impact is not None
    assert "Dragonfly" in div.target_boat_day_impact
    assert "4th" in div.target_boat_day_impact and "6th" in div.target_boat_day_impact
    assert "Firebrand" in div.target_boat_day_impact
    assert "Santas Reign, Dear" in div.target_boat_day_impact

    assert [n.race_label for n in div.race_by_race_impact] == ["Race 4", "Race 5"]
    assert div.race_by_race_impact[0].target_boat_impact is not None
    assert "12.0" in div.race_by_race_impact[0].target_boat_impact
    assert "throwout" in div.race_by_race_impact[0].target_boat_impact.lower()
    assert div.race_by_race_impact[1].target_boat_impact is not None
    assert "8.0" in div.race_by_race_impact[1].target_boat_impact


def test_agent_pre_day_strategic_considerations_day1_day2_and_pre_regatta(tmp_path: Path):
    md_path = tmp_path / "SI.md"
    md_path.write_text("Annapolis Yacht Club. VHF 71.", encoding="utf-8")
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "50577_J105.md").write_text(_DAY3_J105_MD, encoding="utf-8")

    sc_sample = StrategicConsiderations(
        coach_overview="Sail clean starts in the building SSE breeze and protect the left shift.",
        weather_strategy=[
            "Start near the favored pin end to own the persistent left backing shift.",
            "Expect gusts to 19 kt; stay conservative off the line since your throwout is burned.",
        ],
        boats_to_watch=[
            BoatToWatch(
                boat_name="Juggernaut (USA 322, Kyle Bollhorst)",
                watch_category="Direct Rival Ahead",
                standing_or_context="2nd overall (8.0 pts) — 3 pts ahead of Velvet Hammer.",
                tactical_guidance="Track their first-beat lane choice and avoid letting them split to the favored side.",
            ),
            BoatToWatch(
                boat_name="Smoke 'n Oakum (USA 250, Beth Scheidt)",
                watch_category="In-Form Mover",
                standing_or_context="10th overall (34.0 pts after earlier DNCs) but scored 5-4 on Day 3.",
                tactical_guidance="Respect their pace off the line and at the windward mark despite their overall rank.",
            ),
        ],
    )

    captured: dict[str, list] = {"tools": [], "prompts": []}

    class _PreDayModels:
        def generate_content(self, *, model, contents, config):
            names = [
                fd.name
                for t in (config.tools or [])
                for fd in (t.function_declarations or [])
            ]
            captured["tools"].append(names)
            return SimpleNamespace(function_calls=[], candidates=[], text="Pre-day notes.")

        def generate_content_stream(self, *, model, contents, config):
            captured["prompts"].append(str(contents))
            brief = _base_briefing(phase="pre_day", boat_name="Velvet Hammer")
            brief.strategic_considerations = sc_sample
            synth = RegattaBriefingSynthesis.model_validate(brief.model_dump())
            yield SimpleNamespace(text=synth.model_dump_json())

    agent = MorningBriefingAgent(model="gemini-3.6-flash", client=SimpleNamespace(models=_PreDayModels()))
    provider = _StubProvider(md_path, results_dir)
    regatta = RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name="Velvet Hammer")

    # Day 1 pre_day: exposes get_fleet_entries (for Day 1 watch context) while keeping fleet_summary=None
    req_d1 = BriefingRequest(phase="pre_day", day_number=1, target_date="2026-11-15", reason="Day 1 pre-race")
    out_d1 = agent.generate_briefing(regatta, provider, tmp_path / "r50577", req_d1)
    assert "get_fleet_entries" in captured["tools"][-1]
    assert "get_race_results" not in captured["tools"][-1]
    assert out_d1.fleet_summary is None
    assert out_d1.results_recap == []
    assert out_d1.strategic_considerations is not None
    assert "PRE-RACE STRATEGIC CONSIDERATIONS RULE" in captured["prompts"][-1]

    # Day 4 pre_day: hides get_fleet_entries, exposes get_race_results, preserves strategic_considerations
    req_d4 = BriefingRequest(phase="pre_day", day_number=4, target_date="2026-12-06", reason="Day 4 pre-race")
    out_d4 = agent.generate_briefing(regatta, provider, tmp_path / "r50577", req_d4)
    assert "get_fleet_entries" not in captured["tools"][-1]
    assert "get_race_results" in captured["tools"][-1]
    assert out_d4.strategic_considerations is not None
    assert len(out_d4.strategic_considerations.boats_to_watch) == 2

    # pre_regatta: deterministically clears strategic_considerations
    req_pre = BriefingRequest(phase="pre_regatta", target_date="2026-11-15", reason="Pre-regatta")
    out_pre = agent.generate_briefing(regatta, provider, tmp_path / "r50577", req_pre)
    assert out_pre.strategic_considerations is None


def test_render_end_of_day_race_impact_and_pre_day_strategic_considerations_md_and_html():
    # 1. End-of-day boat-specific MD & HTML
    eod = _base_briefing(phase="end_of_day", boat_name="Velvet Hammer")
    eod_md = render_briefing_markdown(eod)
    assert "## Standings & Race Results Recap" in eod_md
    assert eod_md.index("## Race Day Summary") < eod_md.index("## Standings & Race Results Recap")
    assert "**Today's Impact on Velvet Hammer:**" in eod_md
    assert "#### Race-by-Race Impact on Overall Standings" in eod_md
    assert "- **Race 4 — Velvet Hammer Impact:** Finished 2nd" in eod_md
    assert "*Fleet & Rival Context:* Patriot won Race 4" in eod_md
    assert eod_md.index("**Race 4 — Velvet Hammer Impact:**") < eod_md.index("*Fleet & Rival Context:* Patriot won Race 4")
    assert "## Strategic Considerations" not in eod_md

    eod_html = render_briefing_html(eod, stem="day_03_2026-11-29_end_of_day")
    assert eod_html.index("<h2>Race Day Summary</h2>") < eod_html.index('class="stats-grid"') < eod_html.index("<h2>Standings &amp; Race Results Recap</h2>")
    assert "Today&apos;s Impact on Velvet Hammer:" in eod_html
    assert "Race-by-Race Impact on Overall Standings" in eod_html
    assert "Velvet Hammer Impact:" in eod_html
    assert "Fleet &amp; Rival Context:" in eod_html
    assert eod_html.index("Velvet Hammer Impact:") < eod_html.index("Fleet &amp; Rival Context:")
    assert "id=\"strategic-considerations\"" not in eod_html

    # 2. End-of-day boat-agnostic omits target boat impact lines
    eod_gen = _base_briefing(phase="end_of_day", boat_name=None)
    eod_gen_md = render_briefing_markdown(eod_gen)
    assert "#### Race-by-Race Impact on Overall Standings" in eod_gen_md
    assert "- **Race 4:** Patriot won Race 4" in eod_gen_md
    assert "Today's Impact on" not in eod_gen_md
    assert "Fleet & Rival Context" not in eod_gen_md

    # 3. Pre-day Strategic Considerations in MD & HTML (positioned after Boat Setup & before Previous Day Summary)
    pre = _base_briefing(phase="pre_day", boat_name="Velvet Hammer")
    pre.previous_day_summary = "Day 3 saw Races 4 and 5 completed."
    pre.boat_setup_briefing = BoatSetupBriefing(
        boat_name="Velvet Hammer",
        boat_class="J/105",
        tuning_guide_title="Doyle J/105 Tuning Guide",
        setup_headline="Light-air setup with light top batten.",
    )
    pre.strategic_considerations = StrategicConsiderations(
        coach_overview="Focus on clean starts and protecting the left side in a backing SSE breeze.",
        weather_strategy=[
            "Favor the pin end to capitalize on the persistent 18-degree left shift.",
            "Play main traveler and cunningham actively in 19 kt gusts.",
        ],
        boats_to_watch=[
            BoatToWatch(
                boat_name="Juggernaut (USA 322, Kyle Bollhorst)",
                watch_category="Direct Rival Ahead",
                standing_or_context="2nd overall, 8.0 pts (3 pts ahead).",
                tactical_guidance="Stay between Juggernaut and the favored left shift on beat 1.",
            ),
        ],
    )

    pre_md = render_briefing_markdown(pre)
    assert "## Strategic Considerations" in pre_md
    assert "### Weather & Tactical Strategy" in pre_md
    assert "### Boats to Watch on the Water" in pre_md
    assert "**Juggernaut (USA 322, Kyle Bollhorst)** *(Direct Rival Ahead)*" in pre_md
    assert pre_md.index("## Boat Setup & Tuning") < pre_md.index("## Strategic Considerations") < pre_md.index("## Racer Action Checklist")

    pre_html = render_briefing_html(pre, stem="day_04_2026-12-06_pre_day")
    assert "id=\"strategic-considerations\"" in pre_html
    assert "Weather &amp; Tactical Strategy" in pre_html
    assert "Boats to Watch on the Water" in pre_html
    assert "Direct Rival Ahead" in pre_html
    assert pre_html.index("id=\"boat-setup-briefing\"") < pre_html.index("id=\"strategic-considerations\"") < pre_html.index("<h2>Previous Day Summary</h2>")


def test_backward_compatibility_with_legacy_briefing_json():
    legacy_payload = """{
      "regatta_id": "50577",
      "regatta_name": "2026/2027 AYC Frostbite Series 1",
      "provider": "yachtscoring",
      "event_url": "https://www.yachtscoring.com/emenu.cfm?eID=50577",
      "phase": "end_of_day",
      "generated_at": "2026-11-24T14:56:19-05:00",
      "target_date": "2026-11-22",
      "day_number": 2,
      "total_race_days": 6,
      "boat_class_focus": "J/105",
      "boat_name_focus": "Velvet Hammer",
      "headline": "Legacy Day 2 Recap",
      "executive_summary": "Legacy summary.",
      "regatta_summary": {
        "regatta_name": "2026/2027 AYC Frostbite Series 1",
        "venue": {"venue_name": "Annapolis Yacht Club", "latitude": 38.97396, "longitude": -76.48529, "coordinate_source": "geocoded"}
      },
      "next_day_logistics": {},
      "results_recap": [
        {
          "division": "J/105",
          "boats_count": 17,
          "races_completed": 3,
          "top_boats": ["1. Patriot - 5.0 pts"],
          "highlighted_boat_summary": "3rd overall with 9.0 pts.",
          "key_takeaways": "Tight top-3 battle."
        }
      ]
    }"""
    briefing = RegattaBriefing.model_validate_json(legacy_payload)
    assert briefing.strategic_considerations is None
    assert briefing.results_recap[0].race_by_race_impact == []
    assert briefing.results_recap[0].target_boat_day_impact is None

    md = render_briefing_markdown(briefing)
    html = render_briefing_html(briefing, stem="day_02_2026-11-22_end_of_day")
    assert "Race-by-Race Impact" not in md
    assert "Race-by-Race Impact" not in html
    assert "Strategic Considerations" not in md
    assert "Strategic Considerations" not in html

    # Also validate an actual saved legacy JSON file on disk if present in this workspace
    sample_disk_json = Path("regattas/50577_20262027_AYC_Frostbite_Series_1/briefings/velvet_hammer/day_03_2026-11-29_end_of_day.json")
    if sample_disk_json.exists():
        disk_briefing = RegattaBriefing.model_validate_json(sample_disk_json.read_text(encoding="utf-8"))
        assert render_briefing_markdown(disk_briefing)
        assert render_briefing_html(disk_briefing, stem="day_03_2026-11-29_end_of_day")


def test_spec008_stage2_schema_budget_and_draft_conversion():
    schema = RegattaBriefingSynthesis.model_json_schema()
    schema_bytes = len(json.dumps(schema).encode("utf-8"))
    assert schema_bytes < 20000, f"Stage 2 schema exceeded 20KB guard: {schema_bytes} bytes"
    defs = schema.get("$defs", {})
    assert "StrategicConsiderationsDraft" in defs
    assert "PlanExecutionReviewDraft" in defs
    assert "ProcessGoalCheck" in defs
    assert "weather_strategy" not in defs["StrategicConsiderationsDraft"]["properties"]
    assert "source_pre_day_file" not in defs["PlanExecutionReviewDraft"]["properties"]

    base = _base_briefing(phase="end_of_day", boat_name="Velvet Hammer")
    base.plan_execution_review = PlanExecutionReview(
        source_pre_day_file="day_03_2026-11-29_pre_day.json",
        overall_execution_summary="Strong Race 4 execution; Race 5 override cost the discard.",
        start_execution="Won pin end in Race 4 with clean air.",
        beat_execution="Protected left shift well on Beat 1.",
        run_execution="Good gybe-set timing into pressure.",
        process_goal_checks=[
            ProcessGoalCheck(
                goal="Clean pin start with full pace at the gun",
                status="achieved",
                assessment="Debrief confirms clean pin start at speed in Race 4.",
            )
        ],
        carry_forward_focus=["Assign pit to clear lazy jib sheet tail before every tack."],
    )
    synth = RegattaBriefingSynthesis.model_validate(base.model_dump())
    rebuilt = synth.to_regatta_briefing()
    assert rebuilt.plan_execution_review is not None
    assert rebuilt.plan_execution_review.source_pre_day_file == ""
    assert len(rebuilt.plan_execution_review.process_goal_checks) == 1
    assert rebuilt.plan_execution_review.process_goal_checks[0].status == "achieved"


def test_load_same_day_pre_race_plan_priority_and_strict_per_boat_isolation(tmp_path: Path):
    regatta_dir = tmp_path / "50577_test"
    briefings_dir = regatta_dir / "briefings"
    vh_dir = briefings_dir / "velvet_hammer"
    vh_dir.mkdir(parents=True)

    # Empty keys -> unavailable
    assert _load_same_day_pre_race_plan(regatta_dir, day_number=None, target_date=None)["available"] is False

    # Velvet Hammer private pre_day plan in its subfolder
    vh_pre = _base_briefing(phase="pre_day", boat_name="Velvet Hammer")
    vh_pre.weather_briefing = WeatherBriefing(
        target_date="2026-11-29",
        headline_summary="SSE 8-12 kt backing left.",
        wind_range_kts="8.0–12.0 kt",
        dominant_wind_dir="SSE (155°)",
    )
    vh_pre.strategic_considerations = StrategicConsiderations(
        coach_overview="Own the pin end and protect the left.",
        process_goals=[
            "Win the pin end with clean air and full pace at the gun.",
            "Keep active and lazy jib sheets separated on every tack.",
        ],
        start_strategy=["Sight line bias at T-6 min and protect pin lane."],
        beat_plan=["Work left-middle for the persistent backing shift."],
        run_plan=["Gybe onto port into the shoreline puff band."],
    )
    (vh_dir / "day_03_2026-11-29_pre_day.json").write_text(vh_pre.model_dump_json(), encoding="utf-8")

    # Root also contains a legacy Velvet Hammer tagged file (must NOT leak to Dragonfly or generic)
    legacy_vh_root = _base_briefing(phase="pre_day", boat_name="Velvet Hammer")
    legacy_vh_root.strategic_considerations = StrategicConsiderations(coach_overview="VH root legacy plan.")
    (briefings_dir / "day_03_2026-11-29_pre_day.json").write_text(
        legacy_vh_root.model_dump_json(), encoding="utf-8"
    )

    # 1. Velvet Hammer loads its own subfolder plan first
    vh_loaded = _load_same_day_pre_race_plan(
        regatta_dir, day_number=3, target_date="2026-11-29", boat_name="Velvet Hammer"
    )
    assert vh_loaded["available"] is True
    assert vh_loaded["source_pre_day_file"] == "day_03_2026-11-29_pre_day.json"
    assert vh_loaded["has_process_goals"] is True
    assert vh_loaded["weather_headline"] == "SSE 8-12 kt backing left."
    assert "8.0–12.0 kt" in vh_loaded["weather_wind_summary"]
    assert len(vh_loaded["strategic_considerations"]["process_goals"]) == 2

    # 2. Strict per-boat isolation: Dragonfly has NO folder plan, root file belongs to VH -> unavailable!
    df_loaded = _load_same_day_pre_race_plan(
        regatta_dir, day_number=3, target_date="2026-11-29", boat_name="Dragonfly"
    )
    assert df_loaded["available"] is False
    assert df_loaded["strategic_considerations"] is None

    # 3. Boat-agnostic lookup ignores VH-tagged root file -> unavailable!
    gen_loaded = _load_same_day_pre_race_plan(
        regatta_dir, day_number=3, target_date="2026-11-29", boat_name=None
    )
    assert gen_loaded["available"] is False

    # 4. Shared (untagged) root file works as fallback for a named boat (Dragonfly),
    #    while generic (boat_name=None) briefings NEVER load Plan Execution Review!
    shared_pre = _base_briefing(phase="pre_day", boat_name=None)
    shared_pre.strategic_considerations = StrategicConsiderations(
        coach_overview="Shared fleet pre-day plan.",
        process_goals=["Complete pre-start line sight and drift check by T-5."],
        start_strategy=["Check current set on RC anchor line."],
    )
    (briefings_dir / "day_03_pre_day.json").write_text(shared_pre.model_dump_json(), encoding="utf-8")

    gen_shared = _load_same_day_pre_race_plan(
        regatta_dir, day_number=3, target_date="2026-11-29", boat_name=None
    )
    assert gen_shared["available"] is False
    assert gen_shared["strategic_considerations"] is None

    df_fallback = _load_same_day_pre_race_plan(
        regatta_dir, day_number=3, target_date="2026-11-29", boat_name="Dragonfly"
    )
    assert df_fallback["available"] is True
    assert df_fallback["source_pre_day_file"] == "day_03_pre_day.json"


def test_agent_written_race_plan_and_end_of_day_plan_execution_review(tmp_path: Path):
    md_path = tmp_path / "SI.md"
    md_path.write_text("Annapolis Yacht Club. VHF 71.", encoding="utf-8")
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "50577_J105.md").write_text(_DAY3_J105_MD, encoding="utf-8")

    regatta_dir = tmp_path / "r50577"
    vh_dir = regatta_dir / "briefings" / "velvet_hammer"
    vh_dir.mkdir(parents=True)

    # Seed Day 3 morning pre_day plan for Velvet Hammer (2 morning process goals)
    morning_pre = _base_briefing(phase="pre_day", boat_name="Velvet Hammer")
    morning_pre.strategic_considerations = StrategicConsiderations(
        coach_overview="Sail clean pin starts and protect the left shift.",
        process_goals=[
            "Win the pin end with clean air and full pace at the gun",
            "Keep active and lazy jib sheets separated on every tack",
        ],
        start_strategy=["Hold pin lane at T-45s with room to accelerate."],
        beat_plan=["Protect left shift and cover Juggernaut from above."],
        run_plan=["Gybe early into the shoreline pressure lane."],
    )
    (vh_dir / "day_03_2026-11-29_pre_day.json").write_text(morning_pre.model_dump_json(), encoding="utf-8")

    captured: dict[str, list] = {"tools": [], "prompts": []}

    class _PlanReviewModels:
        def __init__(self, mode: str):
            self.mode = mode

        def generate_content(self, *, model, contents, config):
            names = [
                fd.name
                for t in (config.tools or [])
                for fd in (t.function_declarations or [])
            ]
            captured["tools"].append(names)
            # Intentionally exit Stage 1 without calling get_pre_race_plan to verify safety net!
            return SimpleNamespace(function_calls=[], candidates=[], text="Research notes.")

        def generate_content_stream(self, *, model, contents, config):
            captured["prompts"].append(str(contents))
            if self.mode == "pre_day":
                b = _base_briefing(phase="pre_day", boat_name="Velvet Hammer")
                b.strategic_considerations = morning_pre.strategic_considerations
                # Attempt to sneak plan_execution_review into pre_day (must be forced to None)
                b.plan_execution_review = PlanExecutionReview(overall_execution_summary="Should be stripped.")
            else:
                b = _base_briefing(phase="end_of_day", boat_name="Velvet Hammer")
                # Only grade 1 of the 2 morning goals; deterministic finalizer must backfill goal #2 as unobserved!
                b.plan_execution_review = PlanExecutionReview(
                    overall_execution_summary="Unobserved on-water execution pending crew debrief.",
                    start_execution="Debrief question: did you get clean air at the pin end?",
                    beat_execution="Debrief question: did the left shift materialize as forecast?",
                    run_execution="Debrief question: which gybe lane paid downwind?",
                    process_goal_checks=[
                        ProcessGoalCheck(
                            goal="Win the pin end with clean air and full pace at the gun",
                            status="unobserved",
                            assessment="No debrief notes submitted yet — confirm start execution with crew.",
                        )
                    ],
                    carry_forward_focus=["Log start-line bias and tack hygiene in tonight's debrief."],
                )
            synth = RegattaBriefingSynthesis.model_validate(b.model_dump())
            yield SimpleNamespace(text=synth.model_dump_json())

    provider = _StubProvider(md_path, results_dir)
    regatta_vh = RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name="Velvet Hammer")

    # 1. pre_day: get_pre_race_plan NOT exposed; written race plan preserved; plan_execution_review forced None
    pre_agent = MorningBriefingAgent(model="gemini-3.6-flash", client=SimpleNamespace(models=_PlanReviewModels("pre_day")))
    req_pre = BriefingRequest(phase="pre_day", day_number=3, target_date="2026-11-29", reason="Day 3 pre")
    out_pre = pre_agent.generate_briefing(regatta_vh, provider, regatta_dir, req_pre)
    assert "get_pre_race_plan" not in captured["tools"][-1]
    assert out_pre.plan_execution_review is None
    assert out_pre.strategic_considerations is not None
    assert len(out_pre.strategic_considerations.process_goals) == 2
    assert "PRE-RACE STRATEGIC CONSIDERATIONS RULE" in captured["prompts"][-1]
    assert "Written Race Plan & Process Goals" in captured["prompts"][-1]
    assert "STRICTLY PROHIBIT finish-place" in captured["prompts"][-1]

    # 2. end_of_day WITH saved pre_day plan: get_pre_race_plan declared + safety net runs + source stamped + goal #2 backfilled
    eod_agent = MorningBriefingAgent(model="gemini-3.6-flash", client=SimpleNamespace(models=_PlanReviewModels("end_of_day")))
    req_eod = BriefingRequest(phase="end_of_day", day_number=3, target_date="2026-11-29", reason="Day 3 EOD")
    out_eod = eod_agent.generate_briefing(regatta_vh, provider, regatta_dir, req_eod)
    assert "get_pre_race_plan" in captured["tools"][-1]
    assert "POST-RACE PLAN EXECUTION REVIEW RULE" in captured["prompts"][-1]
    assert "NO competitor debrief notes were found" in captured["prompts"][-1]
    assert out_eod.plan_execution_review is not None
    assert out_eod.plan_execution_review.source_pre_day_file == "day_03_2026-11-29_pre_day.json"
    assert len(out_eod.plan_execution_review.process_goal_checks) == 2
    assert all(c.status == "unobserved" for c in out_eod.plan_execution_review.process_goal_checks)
    assert any("Morning Written Race Plan: day_03_2026-11-29_pre_day.json" in s for s in out_eod.sources_used)

    # 3. end_of_day WITHOUT saved pre_day plan (Dragonfly): deterministically forces plan_execution_review = None
    regatta_df = RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name="Dragonfly")
    out_df = eod_agent.generate_briefing(regatta_df, provider, regatta_dir, req_eod)
    assert out_df.plan_execution_review is None

    # 4. end_of_day with LEGACY Spec 007 pre_day JSON (no process_goals): clears hallucinated process_goal_checks
    df_dir = regatta_dir / "briefings" / "dragonfly"
    df_dir.mkdir(parents=True)
    legacy_pre = _base_briefing(phase="pre_day", boat_name="Dragonfly")
    legacy_pre.strategic_considerations = StrategicConsiderations(
        coach_overview="Legacy Spec 007 plan.",
        weather_strategy=["Favor the left in backing breeze."],
    )
    (df_dir / "day_03_2026-11-29_pre_day.json").write_text(legacy_pre.model_dump_json(), encoding="utf-8")
    out_df_legacy = eod_agent.generate_briefing(regatta_df, provider, regatta_dir, req_eod)
    assert out_df_legacy.plan_execution_review is not None
    assert out_df_legacy.plan_execution_review.source_pre_day_file == "day_03_2026-11-29_pre_day.json"
    assert out_df_legacy.plan_execution_review.process_goal_checks == []

    # 5. Generic (boat_name=None) end_of_day: get_pre_race_plan NOT declared and plan_execution_review forced None
    regatta_generic = RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name=None)
    (regatta_dir / "briefings" / "day_03_2026-11-29_pre_day.json").write_text(
        _base_briefing(phase="pre_day", boat_name=None).model_copy(
            update={"strategic_considerations": morning_pre.strategic_considerations}
        ).model_dump_json(),
        encoding="utf-8",
    )
    out_generic = eod_agent.generate_briefing(regatta_generic, provider, regatta_dir, req_eod)
    assert "get_pre_race_plan" not in captured["tools"][-1]
    assert out_generic.plan_execution_review is None


def test_render_written_race_plan_page_eod_review_and_cli_summary(tmp_path: Path, monkeypatch):
    briefings_dir = tmp_path / "briefings"

    pre = _base_briefing(phase="pre_day", boat_name="Velvet Hammer")
    pre.previous_day_summary = "Day 2 completed Races 2 and 3."
    pre.boat_setup_briefing = BoatSetupBriefing(
        boat_name="Velvet Hammer",
        boat_class="J/105",
        tuning_guide_title="Doyle J/105 Tuning Guide",
        setup_headline="Medium rig tune.",
    )
    pre.strategic_considerations = StrategicConsiderations(
        coach_overview="Own clean pin starts and execute crisp tack hygiene.",
        process_goals=[
            "Conquer the pin start with clean air and full pace at the gun",
            "Keep active and lazy jib sheets separated on every tack — zero overrides",
        ],
        start_strategy=["Run a 60-second time-distance check on the pin end at T-5."],
        beat_plan=["Work left-middle on the persistent backing shift."],
        run_plan=["Gybe onto port into shoreline pressure puffs."],
        boats_to_watch=[
            BoatToWatch(
                boat_name="Juggernaut (USA 322)",
                watch_category="Direct Rival Ahead",
                standing_or_context="2nd overall, 3 pts ahead.",
                tactical_guidance="Stay between Juggernaut and the left shift.",
            )
        ],
    )

    pre_paths = write_briefing_outputs(
        pre, briefings_dir, stem="day_03_2026-11-29_pre_day", boat_slug="velvet_hammer"
    )
    assert "race_plan_html" in pre_paths
    assert pre_paths["race_plan_html"].exists()

    pre_md = pre_paths["md"].read_text(encoding="utf-8")
    assert "### Process Goals (How Today Will Be Measured)" in pre_md
    assert "### Written Race Plan" in pre_md
    assert "#### Start Strategy" in pre_md
    assert "#### Beat Plan (Upwind)" in pre_md
    assert "#### Run Plan (Downwind)" in pre_md
    assert "### Weather & Tactical Strategy" not in pre_md

    pre_html = pre_paths["html"].read_text(encoding="utf-8")
    assert "Process Goals (How Today Will Be Measured)" in pre_html
    assert "Open Written Race Plan &rarr;" in pre_html
    assert "day_03_2026-11-29_pre_day_race_plan.html?from=day_03_2026-11-29_pre_day.html" in pre_html
    assert (
        pre_html.index('id="boat-setup-briefing"')
        < pre_html.index('id="strategic-considerations"')
        < pre_html.index("<h2>Previous Day Summary</h2>")
    )

    rp_html = pre_paths["race_plan_html"].read_text(encoding="utf-8")
    assert "Written Race Plan &amp; Process Goals" in rp_html
    assert "Start Strategy" in rp_html
    assert "Beat Plan (Upwind)" in rp_html
    assert "Run Plan (Downwind)" in rp_html
    assert "Juggernaut (USA 322)" in rp_html

    boat_hub_html = pre_paths["boat_hub"].read_text(encoding="utf-8")
    assert "Written Race Plan" in boat_hub_html

    # Now render end_of_day with Plan Execution Review & Competitor Feedback
    eod = _base_briefing(phase="end_of_day", boat_name="Velvet Hammer")
    eod.competitor_feedback = CompetitorFeedbackSection(
        scope="race_day",
        days_covered=[3],
        submissions_count=1,
        source_files=["day3-feedback-velvethammer.md"],
        summary="Strong Race 4 start; winch override forced Race 5 DNF.",
    )
    eod.plan_execution_review = PlanExecutionReview(
        source_pre_day_file="day_03_2026-11-29_pre_day.json",
        overall_execution_summary="Nailed Race 4 start plan; Race 5 sheet override cost the throwout.",
        start_execution="Clean pin-end start at full pace in Race 4.",
        beat_execution="Held left-middle lane well up Beat 1.",
        run_execution="Unobserved on Race 5 after retirement; Race 4 gybe timing paid.",
        process_goal_checks=[
            ProcessGoalCheck(
                goal="Conquer the pin start with clean air and full pace at the gun",
                status="achieved",
                assessment="Race 4 pin start launched cleanly into the left shift.",
            ),
            ProcessGoalCheck(
                goal="Keep active and lazy jib sheets separated on every tack — zero overrides",
                status="missed",
                assessment="Winch override in Race 5 led to retirement (15.0/DNF).",
            ),
        ],
        carry_forward_focus=["Assign pit to clear lazy jib sheet before every tack call."],
    )
    eod_paths = write_briefing_outputs(
        eod, briefings_dir, stem="day_03_2026-11-29_end_of_day", boat_slug="velvet_hammer"
    )
    eod_md = eod_paths["md"].read_text(encoding="utf-8")
    assert "## Plan Execution Review" in eod_md
    assert "### Process Goals Scorecard" in eod_md
    assert "| Conquer the pin start with clean air and full pace at the gun | **Achieved** |" in eod_md
    assert "#### Start Execution" in eod_md
    assert "### Carry-Forward Coaching Focus" in eod_md
    assert (
        eod_md.index("## Standings & Race Results Recap")
        < eod_md.index("## Plan Execution Review")
        < eod_md.index("## Competitor Feedback & On-Water Debrief")
    )

    eod_html = eod_paths["html"].read_text(encoding="utf-8")
    assert 'id="plan-execution-review"' in eod_html
    assert "View Morning Written Race Plan &rarr;" in eod_html
    assert "day_03_2026-11-29_pre_day_race_plan.html?from=day_03_2026-11-29_end_of_day.html" in eod_html
    assert "goal-achieved" in eod_html
    assert "goal-missed" in eod_html
    assert "Carry-Forward Coaching Focus" in eod_html
    assert (
        eod_html.index('id="standings-recap"')
        < eod_html.index('id="plan-execution-review"')
        < eod_html.index('id="competitor-feedback"')
    )

    # Verify CLI _print_briefing_summary rows for pre_day and end_of_day
    import src.morning_briefing as mb_mod

    buf = StringIO()
    monkeypatch.setattr(mb_mod, "console", Console(file=buf, force_terminal=False, width=120))
    _print_briefing_summary(pre, pre_paths, "total 1.0s")
    _print_briefing_summary(eod, eod_paths, "total 1.0s")
    cli_out = buf.getvalue()
    assert "Strategic Brief" in cli_out
    assert "2 process goal(s)" in cli_out
    assert "Written Race Plan" in cli_out
    assert "Plan Review" in cli_out
    assert "1 achieved, 1 missed" in cli_out
