from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from src.agent.briefing_agent import MorningBriefingAgent
from src.briefing.scheduler import BriefingRequest
from src.models.briefing import (
    CompetitorFeedbackDraft,
    CompetitorFeedbackNote,
    CompetitorFeedbackSection,
    CourseInfo,
    CourseMark,
    DivisionStandingSummary,
    EventPageMetadata,
    LogisticsChecklist,
    RaceDaySchedule,
    RegattaBriefing,
    RegattaBriefingSynthesis,
    RegattaSummary,
    ResultsExtractionResult,
    VenueLocation,
)
from src.models.regatta import EventDocument, RegattaExtractionResult, RegattaInput
from src.providers.base import RegattaProvider
from src.render.briefing_renderer import write_briefing_outputs
from src.tools.feedback import load_feedback_for_briefing
from src.tools.results import load_results_from_directory

PROJECT_ROOT = Path(__file__).resolve().parent.parent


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
            notices=[],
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


def test_workspace_feedback_files_and_template_discovery():
    assert (PROJECT_ROOT / "templates" / "feedback_template.md").exists()
    regatta_dir = PROJECT_ROOT / "regattas" / "50577_20262027_AYC_Frostbite_Series_1"
    assert (regatta_dir / "feedback" / "_feedback_template.md").exists()

    # pre_regatta and Day 1 pre_day: no feedback included
    pre_reg = load_feedback_for_briefing(regatta_dir, phase="pre_regatta")
    assert pre_reg["available"] is False
    assert pre_reg["feedback_count"] == 0

    day1_pre = load_feedback_for_briefing(regatta_dir, phase="pre_day", day_number=1, target_date="2026-11-15")
    assert day1_pre["available"] is False
    assert day1_pre["feedback_count"] == 0

    # Day 1 end_of_day: Day 1 only (excludes Day 2 and ignores _feedback_template.md)
    day1_eod = load_feedback_for_briefing(
        regatta_dir,
        phase="end_of_day",
        day_number=1,
        target_date="2026-11-15",
        boat_class="J/105",
        boat_name="Velvet Hammer",
    )
    assert day1_eod["available"] is True
    assert day1_eod["scope"] == "race_day"
    assert day1_eod["days_covered"] == [1]
    assert day1_eod["source_files"] == ["velvet_hammer/day1-feedback-velvethammer.md"]
    assert day1_eod["entries"][0]["race_date"] == "2026-11-15"
    assert day1_eod["entries"][0]["is_focus_boat"] is True

    # Day 2 end_of_day: Day 2 only
    day2_eod = load_feedback_for_briefing(
        regatta_dir,
        phase="end_of_day",
        day_number=2,
        target_date="2026-11-22",
        boat_class="J/105",
        boat_name="Velvet Hammer",
    )
    assert day2_eod["available"] is True
    assert day2_eod["scope"] == "race_day"
    assert day2_eod["days_covered"] == [2]
    assert day2_eod["source_files"] == ["velvet_hammer/day2-feedback-velvethammer.md"]
    assert day2_eod["entries"][0]["race_date"] == "2026-11-22"

    # Day 2 pre_day (generic / no boat_name): feedback MUST NOT be shared on generic briefings
    day2_pre_generic = load_feedback_for_briefing(
        regatta_dir,
        phase="pre_day",
        day_number=2,
        target_date="2026-11-22",
        boat_class="J/105",
    )
    assert day2_pre_generic["available"] is False
    assert day2_pre_generic["feedback_excluded"] is True
    assert day2_pre_generic["feedback_count"] == 0
    assert day2_pre_generic["source_files"] == []

    # Day 2 pre_day (Velvet Hammer): Day 1 only
    day2_pre = load_feedback_for_briefing(
        regatta_dir,
        phase="pre_day",
        day_number=2,
        target_date="2026-11-22",
        boat_class="J/105",
        boat_name="Velvet Hammer",
    )
    assert day2_pre["available"] is True
    assert day2_pre["scope"] == "previous_days"
    assert day2_pre["days_covered"] == [1]
    assert day2_pre["source_files"] == ["velvet_hammer/day1-feedback-velvethammer.md"]

    # Day 3 pre_day: ALL previous days (Day 1 & Day 2 chronologically)
    day3_pre = load_feedback_for_briefing(
        regatta_dir,
        phase="pre_day",
        day_number=3,
        target_date="2026-11-29",
        boat_class="J/105",
        boat_name="Velvet Hammer",
    )
    assert day3_pre["available"] is True
    assert day3_pre["scope"] == "previous_days"
    assert day3_pre["days_covered"] == [1, 2]
    assert day3_pre["feedback_count"] == 2
    assert day3_pre["source_files"] == [
        "velvet_hammer/day1-feedback-velvethammer.md",
        "velvet_hammer/day2-feedback-velvethammer.md",
    ]
    assert all(e["is_focus_boat"] for e in day3_pre["entries"])

    # Another boat (Dragonfly) MUST NOT receive Velvet Hammer's private debrief files
    day3_dragonfly = load_feedback_for_briefing(
        regatta_dir,
        phase="pre_day",
        day_number=3,
        target_date="2026-11-29",
        boat_class="J/105",
        boat_name="Dragonfly",
    )
    assert day3_dragonfly["available"] is False
    assert day3_dragonfly["feedback_count"] == 0
    assert day3_dragonfly["source_files"] == []


def test_feedback_frontmatter_date_fallback_class_filter_and_warnings(tmp_path: Path):
    # Missing feedback folder degrades gracefully
    missing = load_feedback_for_briefing(tmp_path / "empty_regatta", phase="end_of_day", day_number=1)
    assert missing["available"] is False
    assert missing["warnings"] == []

    regatta_dir = tmp_path / "regatta_50577"
    fb_dir = regatta_dir / "feedback"
    fb_dir.mkdir(parents=True)

    # Ignored files
    (fb_dir / "_feedback_template.md").write_text("---\nday: 2\n---\nTemplate body", encoding="utf-8")
    (fb_dir / "TEMPLATE.md").write_text("day: 2\nTemplate", encoding="utf-8")
    (fb_dir / "README.md").write_text("Instructions", encoding="utf-8")
    (fb_dir / ".hidden.md").write_text("Hidden", encoding="utf-8")

    # Frontmatter file for Day 2 J/105
    (fb_dir / "notes_patriot.md").write_text(
        "---\n"
        "day: 2\n"
        "date: 2026-11-22\n"
        "boat: Patriot\n"
        "sail_number: USA 242\n"
        "boat_class: J/105\n"
        "author: Ray\n"
        "---\n"
        "Left end favored on port start; stayed in pressure down the run.\n",
        encoding="utf-8",
    )
    # Different class (ORC 1) should be excluded when boat_class="J/105"
    (fb_dir / "day2-feedback-moxie.md").write_text(
        "---\n"
        "day: 2\n"
        "boat: Moxie\n"
        "boat_class: ORC 1\n"
        "---\n"
        "Different class notes.\n",
        encoding="utf-8",
    )
    # Plain .txt matched by ISO date in filename (no frontmatter, no class -> included)
    (fb_dir / "2026-11-22-feedback-juggernaut.txt").write_text(
        "Strong puffs down the harbor reach.\n",
        encoding="utf-8",
    )
    # Future Day 3 note (must NOT leak into Day 2 end_of_day or Day 3 pre_day)
    (fb_dir / "day3-feedback-velvethammer.md").write_text(
        "Future race notes from Day 3.\n",
        encoding="utf-8",
    )
    # Unmatchable file (no day or date anywhere -> emits warning and is skipped)
    (fb_dir / "unlabeled_notes.md").write_text(
        "Some general thoughts with no date or day number.\n",
        encoding="utf-8",
    )

    # Boat-specific run (boat_name="Patriot"): ONLY Patriot's own debrief is returned; Juggernaut's is isolated
    eod_d2 = load_feedback_for_briefing(
        regatta_dir,
        phase="end_of_day",
        day_number=2,
        target_date="2026-11-22",
        boat_class="J/105",
        boat_name="Patriot",
    )
    assert eod_d2["available"] is True
    assert eod_d2["feedback_count"] == 1
    assert eod_d2["source_files"] == ["notes_patriot.md"]
    assert "2026-11-22-feedback-juggernaut.txt" not in eod_d2["source_files"]
    assert "day2-feedback-moxie.md" not in eod_d2["source_files"]
    assert "day3-feedback-velvethammer.md" not in eod_d2["source_files"]
    assert any("unlabeled_notes.md" in w for w in eod_d2["warnings"])

    patriot_entry = eod_d2["entries"][0]
    assert patriot_entry["boat_name"] == "Patriot"
    assert patriot_entry["author"] == "Ray"
    assert patriot_entry["is_focus_boat"] is True

    # Boat-specific subfolder feedback/<boat_slug>/day2-notes.md is isolated to Dragonfly only
    df_fb_dir = fb_dir / "dragonfly"
    df_fb_dir.mkdir()
    (df_fb_dir / "day2-notes.md").write_text("Dragonfly private Day 2 debrief notes.\n", encoding="utf-8")
    eod_df = load_feedback_for_briefing(
        regatta_dir,
        phase="end_of_day",
        day_number=2,
        target_date="2026-11-22",
        boat_class="J/105",
        boat_name="Dragonfly",
    )
    assert eod_df["available"] is True
    assert eod_df["source_files"] == ["dragonfly/day2-notes.md"]
    assert eod_df["entries"][0]["boat_name"].lower() == "dragonfly"

    # Generic (no boat_name) runs MUST NEVER receive any boat's feedback — neither pre_day nor end_of_day
    for generic_phase, generic_day, generic_date in (
        ("pre_day", 3, "2026-11-29"),
        ("end_of_day", 2, "2026-11-22"),
    ):
        generic_fb = load_feedback_for_briefing(
            regatta_dir,
            phase=generic_phase,
            day_number=generic_day,
            target_date=generic_date,
            boat_class="J/105",
            boat_name=None,
        )
        assert generic_fb["available"] is False
        assert generic_fb["feedback_excluded"] is True
        assert generic_fb["feedback_count"] == 0
        assert generic_fb["source_files"] == []


def _make_synthesis_draft(phase: str, day_number: int | None, target_date: str | None) -> RegattaBriefingSynthesis:
    return RegattaBriefingSynthesis(
        regatta_id="50577",
        regatta_name="2026/2027 AYC Frostbite Series 1",
        provider="yachtscoring",
        event_url="https://www.yachtscoring.com/emenu.cfm?eID=50577",
        phase=phase,  # type: ignore[arg-type]
        generated_at="2026-11-22T18:00:00-05:00",
        target_date=target_date,
        day_number=day_number,
        total_race_days=6,
        boat_class_focus="J/105",
        boat_name_focus="Velvet Hammer",
        headline=f"Day {day_number or 1} Briefing — J/105",
        executive_summary=(
            "Velvet Hammer finished 2nd in Race 3 to hold 3rd overall (9.0 pts), capitalizing on "
            "downwind puffs and left shifts while noting traffic on the second beat."
        ),
        regatta_summary=RegattaSummary(
            regatta_name="2026/2027 AYC Frostbite Series 1",
            start_date="2026-11-15",
            end_date="2026-12-20",
            race_days=[
                RaceDaySchedule(day_number=1, date="2026-11-15", day_of_week="Sunday", scheduled_races=2),
                RaceDaySchedule(day_number=2, date="2026-11-22", day_of_week="Sunday", scheduled_races=2),
                RaceDaySchedule(day_number=3, date="2026-11-29", day_of_week="Sunday", scheduled_races=2),
            ],
            venue=VenueLocation(
                venue_name="Annapolis Yacht Club",
                racing_area="Spa Creek & Severn River",
                latitude=38.9737,
                longitude=-76.4811,
                coordinate_source="document",
                timezone="America/New_York",
            ),
            eligible_classes=["J/105"],
        ),
        previous_day_summary=(
            "Through Days 1-2, Velvet Hammer holds 3rd overall (2-5-2); crew feedback highlights "
            "seawall current relief on Day 1 and puff/lull downwind trim on Day 2."
            if phase == "pre_day" and (day_number or 0) >= 2
            else ""
        ),
        next_day_logistics=LogisticsChecklist(vhf_channels=["VHF Ch 71"]),
        action_items=["Sail cleanly out of fleet traffic and trim actively in puffs and lulls."],
        results_recap=[
            DivisionStandingSummary(
                division="J/105",
                boats_count=17,
                races_completed=3,
                top_boats=["1. Patriot - 5.0 pts", "2. Juggernaut - 6.0 pts", "3. Velvet Hammer - 9.0 pts"],
                highlighted_boat_summary="Velvet Hammer is 3rd overall (9.0 pts).",
            )
        ],
        competitor_feedback=CompetitorFeedbackDraft(
            summary="Competitor notes highlight port-favored starts, seawall pressure, and downwind puff execution.",
            observed_conditions=["Light puffy northeasterly with left shifts off the Naval Academy seawall."],
            tactical_and_execution_themes=["Up in lulls, down in puffs downwind; avoid shorter-course fleet traffic."],
            coaching_recommendations=["Protect clear lanes off the start and anticipate multi-fleet mark congestion."],
            competitor_notes=[
                CompetitorFeedbackNote(
                    boat_name="Velvet Hammer",
                    day_number=2 if phase == "end_of_day" else 1,
                    race_date="2026-11-22" if phase == "end_of_day" else "2026-11-15",
                    source_file=(
                        "day2-feedback-velvethammer.md"
                        if phase == "end_of_day"
                        else "day1-feedback-velvethammer.md"
                    ),
                    crew_summary="Brian, Reid (tactics), Darby (jib), Gabe (jib), Kelly (main)",
                    conditions_observed="Light puffy NE with building flood current.",
                    race_highlights=["Started on port, recovered from 5th-6th to lead at leeward mark, finished 2nd."],
                    key_takeaways=["Trimming to wind in puffs/lulls and avoiding traffic were decisive."],
                )
            ],
        ),
        next_day_preview="Race Day 3 is Sunday, Nov 29 (4th race unlocks discard).",
    )


def test_agent_competitor_feedback_end_of_day_and_pre_day_causal_flow(tmp_path: Path):
    regatta_dir = tmp_path / "r50577"
    fb_dir = regatta_dir / "feedback"
    fb_dir.mkdir(parents=True)
    (fb_dir / "day1-feedback-velvethammer.md").write_text(
        "# sailing notes\nfrostbite nov 15, 2026\n# feedback\nSea wall current relief worked.\n",
        encoding="utf-8",
    )
    (fb_dir / "day2-feedback-velvethammer.md").write_text(
        "# sailing notes\nfrostbite nov 22, 2026\n# feedback\nLight puffy NE; up in lulls, down in puffs.\n",
        encoding="utf-8",
    )
    (fb_dir / "day3-feedback-velvethammer.md").write_text(
        "# sailing notes\nfrostbite nov 29, 2026\n# feedback\nDay 3 future notes.\n",
        encoding="utf-8",
    )

    md_path = tmp_path / "SI.md"
    md_path.write_text("Annapolis Yacht Club. 38° 58.42' N, 076° 28.87' W. VHF 71.", encoding="utf-8")
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "50577_J105.md").write_text(
        "# J/105\n\n|  | Boat Name | Total | R 1 | R 2 | R 3 |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| 1. | Patriot | 5.0 | 1.0 | 1.0 | 3.0 |\n"
        "| 2. | Juggernaut | 6.0 | 3.0 | 2.0 | 1.0 |\n"
        "| 3. | Velvet Hammer | 9.0 | 2.0 | 5.0 | 2.0 |\n",
        encoding="utf-8",
    )
    race_days = [
        RaceDaySchedule(day_number=1, date="2026-11-15", day_of_week="Sunday", scheduled_races=2),
        RaceDaySchedule(day_number=2, date="2026-11-22", day_of_week="Sunday", scheduled_races=2),
        RaceDaySchedule(day_number=3, date="2026-11-29", day_of_week="Sunday", scheduled_races=2),
    ]
    regatta = RegattaInput(
        regatta_id="50577",
        name="2026/2027 AYC Frostbite Series 1",
        boat_class="J/105",
        boat_name="Velvet Hammer",
    )
    provider = _StubProvider(md_path, results_dir)

    def _run_phase(req: BriefingRequest):
        captured: dict = {"tools": [], "stage2_prompt": ""}
        draft = _make_synthesis_draft(req.phase, req.day_number, req.target_date)

        class _FakeModels:
            def generate_content(self, *, model, contents, config):
                for t in config.tools or []:
                    for fd in t.function_declarations or []:
                        captured["tools"].append(fd.name)
                return SimpleNamespace(function_calls=[], candidates=[], text="Research notes.")

            def generate_content_stream(self, *, model, contents, config):
                captured["stage2_prompt"] = str(contents)
                yield SimpleNamespace(text=draft.model_dump_json())

        agent = MorningBriefingAgent(model="gemini-3.6-flash", client=SimpleNamespace(models=_FakeModels()))
        briefing = agent.generate_briefing(regatta, provider, regatta_dir, req, race_days=race_days)
        return briefing, captured

    # 1. pre_regatta & pre_day Day 1: tool NOT declared and competitor_feedback forced None
    for pre_req in (
        BriefingRequest(phase="pre_regatta", target_date="2026-11-15"),
        BriefingRequest(phase="pre_day", day_number=1, target_date="2026-11-15"),
    ):
        br, cap = _run_phase(pre_req)
        assert "get_competitor_feedback" not in cap["tools"]
        assert br.competitor_feedback is None

    # 2. end_of_day Day 2: tool declared, safety net loads Day 2 only, Race Day Summary prompt included
    eod_d2, cap_eod = _run_phase(
        BriefingRequest(phase="end_of_day", day_number=2, target_date="2026-11-22", total_race_days=6)
    )
    assert "get_competitor_feedback" in cap_eod["tools"]
    assert "RACE DAY SUMMARY (`executive_summary`)" in cap_eod["stage2_prompt"]
    assert eod_d2.competitor_feedback is not None
    assert eod_d2.competitor_feedback.scope == "race_day"
    assert eod_d2.competitor_feedback.days_covered == [2]
    assert eod_d2.competitor_feedback.submissions_count == 1
    assert eod_d2.competitor_feedback.source_files == ["day2-feedback-velvethammer.md"]
    assert any("Competitor Feedback (Day 2): day2-feedback-velvethammer.md" in s for s in eod_d2.sources_used)

    # 3. pre_day Day 3: tool declared, safety net loads ALL prior days (Days 1 & 2, NOT Day 3)
    pre_d3, cap_pre = _run_phase(
        BriefingRequest(phase="pre_day", day_number=3, target_date="2026-11-29", total_race_days=6)
    )
    assert "get_competitor_feedback" in cap_pre["tools"]
    assert "ALL PREVIOUS RACE DAYS" in cap_pre["stage2_prompt"]
    assert pre_d3.competitor_feedback is not None
    assert pre_d3.competitor_feedback.scope == "previous_days"
    assert pre_d3.competitor_feedback.days_covered == [1, 2]
    assert pre_d3.competitor_feedback.submissions_count == 2
    assert pre_d3.competitor_feedback.source_files == [
        "day1-feedback-velvethammer.md",
        "day2-feedback-velvethammer.md",
    ]
    assert any("Competitor Feedback (Day 1): day1-feedback-velvethammer.md" in s for s in pre_d3.sources_used)
    assert any("Competitor Feedback (Day 2): day2-feedback-velvethammer.md" in s for s in pre_d3.sources_used)
    assert not any("day3-feedback-velvethammer.md" in s for s in pre_d3.sources_used)

    # 4. Generic regatta briefing (boat_name=None): get_competitor_feedback NOT declared and feedback forced None on BOTH pre_day & end_of_day
    generic_regatta = RegattaInput(
        regatta_id="50577",
        name="2026/2027 AYC Frostbite Series 1",
        boat_class="J/105",
        boat_name=None,
    )
    for gen_req in (
        BriefingRequest(phase="pre_day", day_number=3, target_date="2026-11-29", total_race_days=6),
        BriefingRequest(phase="end_of_day", day_number=2, target_date="2026-11-22", total_race_days=6),
    ):
        gen_cap: dict = {"tools": []}
        gen_draft = _make_synthesis_draft(gen_req.phase, gen_req.day_number, gen_req.target_date)
        gen_draft.boat_name_focus = None

        class _GenModels:
            def generate_content(self, *, model, contents, config):
                for t in config.tools or []:
                    for fd in t.function_declarations or []:
                        gen_cap["tools"].append(fd.name)
                return SimpleNamespace(function_calls=[], candidates=[], text="Research notes.")

            def generate_content_stream(self, *, model, contents, config):
                yield SimpleNamespace(text=gen_draft.model_dump_json())

        gen_agent = MorningBriefingAgent(model="gemini-3.6-flash", client=SimpleNamespace(models=_GenModels()))
        gen_br = gen_agent.generate_briefing(generic_regatta, provider, regatta_dir, gen_req, race_days=race_days)
        assert "get_competitor_feedback" not in gen_cap["tools"]
        assert gen_br.competitor_feedback is None
        assert not any("Competitor Feedback" in s for s in gen_br.sources_used)


def test_renderer_renders_competitor_feedback_for_end_of_day_and_pre_day(tmp_path: Path):
    briefings_dir = tmp_path / "50577_test" / "briefings"

    # End-of-day Day 2 rendering
    eod_briefing = _make_synthesis_draft("end_of_day", 2, "2026-11-22").to_regatta_briefing()
    eod_briefing.post_race_deadlines = ["Protest deadline: 11:00 Monday via email."]
    assert eod_briefing.competitor_feedback is not None
    eod_briefing.competitor_feedback.scope = "race_day"
    eod_briefing.competitor_feedback.days_covered = [2]
    eod_briefing.competitor_feedback.submissions_count = 1
    eod_briefing.competitor_feedback.source_files = ["day2-feedback-velvethammer.md"]

    eod_paths = write_briefing_outputs(eod_briefing, briefings_dir, stem="day_02_2026-11-22_end_of_day")
    loaded_eod = RegattaBriefing.model_validate_json(eod_paths["json"].read_text(encoding="utf-8"))
    assert loaded_eod.competitor_feedback is not None
    assert loaded_eod.competitor_feedback.days_covered == [2]

    eod_md = eod_paths["md"].read_text(encoding="utf-8")
    assert "../feedback/day2-feedback-velvethammer.md" in eod_md
    expected_md_order = [
        "## Race Day Summary",
        "## Standings & Race Results Recap",
        "## Competitor Feedback & On-Water Debrief (Day 2)",
        "## Competitor Debrief Notes",
        "## Next-Day Preview & Lookahead",
        "## Post-Race Deadlines & Filing Windows",
        "## Racer Action Checklist",
        "## Multi-Day Racing Schedule",
    ]
    md_positions = [eod_md.index(h) for h in expected_md_order]
    assert md_positions == sorted(md_positions), f"Unexpected MD section order: {md_positions}"

    eod_html = eod_paths["html"].read_text(encoding="utf-8")
    assert 'id="competitor-feedback"' in eod_html
    assert 'id="competitor-debrief-notes"' in eod_html
    assert "../feedback/day2-feedback-velvethammer.md" in eod_html
    assert "1 Submission" in eod_html
    expected_html_order = [
        "<h2>Race Day Summary</h2>",
        "<h2>Standings &amp; Race Results Recap</h2>",
        "Competitor Feedback &amp; On-Water Debrief",
        'id="competitor-debrief-notes"',
        "<h2>Next-Day Preview &amp; Lookahead</h2>",
        "<h3>Post-Race Deadlines &amp; Filing Windows</h3>",
        "<h2>Racer Action Checklist</h2>",
        "<h2>Multi-Day Racing Schedule</h2>",
    ]
    html_positions = [eod_html.index(h) for h in expected_html_order]
    assert html_positions == sorted(html_positions), f"Unexpected HTML section order: {html_positions}"

    # Pre-day Day 3 rendering (Days 1 & 2 combined)
    pre_briefing = _make_synthesis_draft("pre_day", 3, "2026-11-29").to_regatta_briefing()
    pre_briefing.course_info = CourseInfo(
        course_area="Severn River",
        marks_list=[CourseMark(mark_id="13", description="Green Can 13")],
    )
    pre_briefing.competitor_feedback = CompetitorFeedbackSection(
        scope="previous_days",
        days_covered=[1, 2],
        target_date="2026-11-29",
        submissions_count=2,
        source_files=["day1-feedback-velvethammer.md", "day2-feedback-velvethammer.md"],
        summary="Across Days 1-2, seawall current relief and downwind puff trim proved decisive.",
        observed_conditions=["Seawall current relief on ebb; left puffs off the Naval Academy wall."],
        tactical_and_execution_themes=["Up in lulls, down in puffs; avoid fleet traffic on shorter-course marks."],
        coaching_recommendations=["Keep clear lanes off the start and verify seawall current relief early."],
        competitor_notes=[
            CompetitorFeedbackNote(
                boat_name="Velvet Hammer",
                day_number=1,
                race_date="2026-11-15",
                source_file="day1-feedback-velvethammer.md",
                race_highlights=["Naval Academy seawall relief paid upwind."],
                key_takeaways=["Sail shifts upwind, stay in velocity downwind."],
            ),
            CompetitorFeedbackNote(
                boat_name="Velvet Hammer",
                day_number=2,
                race_date="2026-11-22",
                source_file="day2-feedback-velvethammer.md",
                race_highlights=["Recovered from 5th-6th to finish 2nd."],
                key_takeaways=["Up in lulls, down in puffs; stay clear of traffic."],
            ),
        ],
    )

    pre_paths = write_briefing_outputs(pre_briefing, briefings_dir, stem="day_03_2026-11-29_pre_day")
    pre_md = pre_paths["md"].read_text(encoding="utf-8")
    assert "## Prior-Day Competitor Feedback & Lessons Learned (Days 1 & 2)" in pre_md
    assert "### Coaching Focus for Today's Racing" in pre_md
    assert pre_md.index("## Previous Day Summary") < pre_md.index(
        "## Prior-Day Competitor Feedback & Lessons Learned (Days 1 & 2)"
    ) < pre_md.index("## Course, Marks & Diagrams")

    pre_html = pre_paths["html"].read_text(encoding="utf-8")
    assert "Prior-Day Feedback" in pre_html
    assert "Prior-Day Competitor Feedback &amp; Lessons Learned" in pre_html
    assert "2 Submissions" in pre_html
    assert "Day 1" in pre_html and "Day 2" in pre_html
    assert "../feedback/day1-feedback-velvethammer.md" in pre_html
    assert "../feedback/day2-feedback-velvethammer.md" in pre_html
