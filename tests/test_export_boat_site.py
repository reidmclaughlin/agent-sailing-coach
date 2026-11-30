"""Tests for isolated per-boat static site export (Cloudflare Pages bundles)."""

from pathlib import Path
import re

from types import SimpleNamespace

from src.export_boat_site import (
    BoatSiteExportResult,
    cloudflare_project_name,
    deploy_to_cloudflare_pages,
    discover_exportable_boats,
    export_boat_bundle,
    main as export_main,
    resolve_boat_hosting,
)
from src.models.boat import (
    BaseRigSetup,
    RigSettingEntry,
    WindConditionSetup,
)
from src.models.briefing import (
    BoatSetupBriefing,
    CompetitorFeedbackNote,
    CompetitorFeedbackSection,
    CourseDiagramRef,
    CourseInfo,
    CourseMark,
    LogisticsChecklist,
    NOAAStationInfo,
    RegattaBriefing,
    RegattaSummary,
    TacticalTideCurrentAnalysis,
    TidalCurrentBriefing,
    TideEvent,
    VenueLocation,
    WeatherBriefing,
    WeatherTimelineStep,
)
from src.render.briefing_renderer import write_briefing_outputs


def _make_boat_briefing(
    *,
    boat_name: str | None,
    sailmaker: str = "",
    feedback_file: str | None = None,
    phase: str = "pre_day",
    day_number: int | None = 3,
    target_date: str | None = "2026-11-29",
) -> RegattaBriefing:
    wb = (
        WeatherBriefing(
            target_date=target_date or "2026-11-29",
            forecast_context="Race Day 3 Forecast (2026-11-29)",
            first_warning_time="12:00 EST",
            fetched_at="2026-11-29T08:00:00-05:00",
            headline_summary="SSE 6-10 kt building.",
            wind_range_kts="6.0–10.0 kt",
            dominant_wind_dir="SSE (150°)",
            temp_range_f="45°F–50°F",
            timeline=[
                WeatherTimelineStep(
                    timestamp="2026-11-29T12:00:00-05:00",
                    local_time_label="12:00 EST",
                    wind_speed_kts=7.0,
                    wind_gust_kts=11.0,
                    wind_deg=150,
                    wind_cardinal="SSE",
                    temp_f=48.0,
                    temp_c=8.9,
                ),
                WeatherTimelineStep(
                    timestamp="2026-11-29T12:15:00-05:00",
                    local_time_label="12:15 EST",
                    wind_speed_kts=8.0,
                    wind_gust_kts=12.5,
                    wind_deg=148,
                    wind_cardinal="SSE",
                    temp_f=48.5,
                    temp_c=9.2,
                ),
            ],
        )
        if phase == "pre_day"
        else None
    )
    tb = (
        TidalCurrentBriefing(
            query_lat=38.9737,
            query_lon=-76.4811,
            race_date="2026-11-29",
            window_start="2026-11-29T09:00:00-05:00",
            window_end="2026-11-29T16:30:00-05:00",
            fetched_at="2026-11-29T08:00:00-05:00",
            tide_station=NOAAStationInfo(
                station_id="8575512",
                name="Annapolis",
                latitude=38.9833,
                longitude=-76.4816,
                distance_nm=0.6,
            ),
            tide_events=[
                TideEvent(
                    timestamp="2026-11-29 11:30",
                    local_time_label="11:30 EST",
                    event_type="H",
                    height_ft=1.4,
                    in_race_window=True,
                )
            ],
            tactical_analysis=TacticalTideCurrentAnalysis(
                race_window_timeline="High tide at 11:30 EST then ebbing."
            ),
        )
        if phase == "pre_day"
        else None
    )
    bs = (
        BoatSetupBriefing(
            boat_name=boat_name,
            boat_class="J/105",
            sailmaker=sailmaker,
            source_pdf=f"{sailmaker.lower().replace(' ', '_')}.pdf",
            tuning_guide_title=f"{sailmaker} J/105 Guide",
            forecast_matched=True,
            base_rig_setup=BaseRigSetup(
                base_shroud_settings=[RigSettingEntry(control="Uppers", setting="38")]
            ),
            primary_band=WindConditionSetup(
                band_name="Light-Med",
                wind_min_kts=6.0,
                wind_max_kts=10.0,
                rig_settings=[RigSettingEntry(control="Uppers", setting="40")],
            ),
            reference_bands=[
                WindConditionSetup(
                    band_name="Light-Med",
                    wind_min_kts=6.0,
                    wind_max_kts=10.0,
                    rig_settings=[RigSettingEntry(control="Uppers", setting="40")],
                )
            ],
        )
        if boat_name and sailmaker
        else None
    )
    cf = (
        CompetitorFeedbackSection(
            scope="previous_days",
            days_covered=[2],
            submissions_count=1,
            source_files=[feedback_file],
            summary=f"Private debrief for {boat_name}.",
            competitor_notes=[
                CompetitorFeedbackNote(
                    boat_name=boat_name or "Boat",
                    day_number=2,
                    source_file=feedback_file,
                    race_highlights=[f"{boat_name} private race note."],
                )
            ],
        )
        if feedback_file and boat_name
        else None
    )
    return RegattaBriefing(
        regatta_id="50577",
        regatta_name="AYC Frostbite Series 1",
        event_url="https://www.yachtscoring.com/emenu.cfm?eID=50577",
        phase=phase,  # type: ignore[arg-type]
        generated_at="2026-11-27T11:00:00-05:00",
        target_date=target_date,
        day_number=day_number,
        total_race_days=6,
        boat_class_focus="J/105",
        boat_name_focus=boat_name,
        headline=f"Day {day_number or 0} Briefing — {boat_name or 'Fleet'}",
        executive_summary=f"Summary for {boat_name or 'Fleet'}.",
        regatta_summary=RegattaSummary(
            regatta_name="AYC Frostbite Series 1",
            start_date="2026-11-15",
            end_date="2026-12-20",
            venue=VenueLocation(
                venue_name="Annapolis Yacht Club",
                latitude=38.9737,
                longitude=-76.4811,
                coordinate_source="document",
            ),
        ),
        course_info=CourseInfo(
            course_area="Severn River",
            marks_list=[CourseMark(mark_id="13", description="Green Can 13")],
            diagram_images=[
                CourseDiagramRef(
                    title="Course Page 1",
                    image_path="../images/course_p1.png",
                    caption="Severn River",
                )
            ],
        ),
        weather_briefing=wb,
        tidal_current_briefing=tb,
        boat_setup_briefing=bs,
        competitor_feedback=cf,
        next_day_logistics=LogisticsChecklist(vhf_channels=["VHF Ch 71"]),
    )


def _assert_no_broken_local_links(bundle_dir: Path) -> None:
    broken: list[tuple[str, str]] = []
    for html_file in bundle_dir.rglob("*.html"):
        text = html_file.read_text(encoding="utf-8")
        for attr_val in re.findall(r'(?:href|src)="([^"]+)"', text):
            if attr_val.startswith(("http://", "https://", "#")):
                continue
            rel = attr_val.split("?")[0].split("#")[0]
            target = (html_file.parent / rel).resolve()
            if not target.exists():
                broken.append((str(html_file.relative_to(bundle_dir)), attr_val))
    assert broken == [], f"Broken local links in {bundle_dir}: {broken}"


def test_export_boat_site_isolation_assets_and_links(tmp_path: Path):
    regattas_dir = tmp_path / "regattas"
    reg_slug = "50577_AYC_Frostbite"
    reg_dir = regattas_dir / reg_slug
    briefings_dir = reg_dir / "briefings"

    # Populate images, per-boat feedback, and raw caches that must NOT leak into bundles
    (reg_dir / "images").mkdir(parents=True)
    (reg_dir / "images" / "course_p1.png").write_bytes(b"PNGDATA")
    (reg_dir / "images" / "unused_diagram.png").write_bytes(b"UNUSED")
    (reg_dir / "feedback").mkdir(parents=True)
    (reg_dir / "feedback" / "day2-velvethammer.md").write_text("Velvet Hammer private debrief.", encoding="utf-8")
    (reg_dir / "feedback" / "day2-dragonfly.md").write_text("Dragonfly private debrief.", encoding="utf-8")
    (reg_dir / "weather").mkdir(parents=True)
    (reg_dir / "weather" / "owm_cache.json").write_text('{"secret": true}', encoding="utf-8")
    (reg_dir / "pdf").mkdir(parents=True)
    (reg_dir / "pdf" / "SI.pdf").write_bytes(b"%PDF-1.4")

    # Dragonfly uses canonical subfolder; Velvet Hammer uses legacy root folder; plus shared pre_regatta
    df_br = _make_boat_briefing(
        boat_name="Dragonfly",
        sailmaker="North Sails",
        feedback_file="day2-dragonfly.md",
    )
    vh_br = _make_boat_briefing(
        boat_name="Velvet Hammer",
        sailmaker="Doyle Sailmakers",
        feedback_file="day2-velvethammer.md",
    )
    shared_br = _make_boat_briefing(
        boat_name=None,
        phase="pre_regatta",
        day_number=None,
        target_date=None,
    )

    write_briefing_outputs(df_br, briefings_dir, stem="day_03_2026-11-29_pre_day", boat_slug="dragonfly")
    write_briefing_outputs(vh_br, briefings_dir, stem="day_03_2026-11-29_pre_day", boat_slug=None)
    write_briefing_outputs(shared_br, briefings_dir, stem="pre_regatta", boat_slug=None)

    discovered = discover_exportable_boats(regattas_dir)
    assert discovered == [("dragonfly", "Dragonfly"), ("velvet_hammer", "Velvet Hammer")]

    dist_dir = tmp_path / "dist"
    df_res = export_boat_bundle(regattas_dir, dist_dir, "dragonfly", boat_name_hint="Dragonfly")
    vh_res = export_boat_bundle(
        regattas_dir,
        dist_dir,
        "velvet_hammer",
        boat_name_hint="Velvet Hammer",
        include_shared=True,
    )

    # Dragonfly bundle: isolated, complete, zero Velvet Hammer files/text, zero raw caches
    assert df_res.briefings_count == 1
    assert df_res.project_name == "dragonfly-briefings"
    assert df_res.missing_assets == []
    assert (df_res.bundle_dir / "index.html").exists()
    assert (df_res.bundle_dir / "robots.txt").read_text(encoding="utf-8").startswith("User-agent:")
    assert "X-Robots-Tag: noindex, nofollow" in (df_res.bundle_dir / "_headers").read_text(encoding="utf-8")
    assert (df_res.bundle_dir / reg_slug / "images" / "course_p1.png").exists()
    assert not (df_res.bundle_dir / reg_slug / "images" / "unused_diagram.png").exists()
    assert (df_res.bundle_dir / reg_slug / "feedback" / "day2-dragonfly.md").exists()
    assert not (df_res.bundle_dir / reg_slug / "feedback" / "day2-velvethammer.md").exists()
    assert not (df_res.bundle_dir / reg_slug / "weather").exists()
    assert not (df_res.bundle_dir / reg_slug / "pdf").exists()
    assert (df_res.bundle_dir / reg_slug / "briefings" / "day_03_2026-11-29_pre_day_forecast_timeline.html").exists()
    assert (df_res.bundle_dir / reg_slug / "briefings" / "day_03_2026-11-29_pre_day_tides_currents.html").exists()
    assert (df_res.bundle_dir / reg_slug / "briefings" / "courses_marks_diagrams.html").exists()
    assert (df_res.bundle_dir / reg_slug / "briefings" / "quick_tune_reference.html").exists()
    assert "Velvet Hammer" not in (df_res.bundle_dir / reg_slug / "briefings" / "index.html").read_text(encoding="utf-8")
    assert "Dragonfly" in (df_res.bundle_dir / "index.html").read_text(encoding="utf-8")
    _assert_no_broken_local_links(df_res.bundle_dir)

    # Velvet Hammer bundle (with --include-shared): includes Velvet Hammer + shared pre_regatta, zero Dragonfly
    assert vh_res.briefings_count == 2
    assert vh_res.project_name == "velvet-hammer-briefings"
    assert (vh_res.bundle_dir / reg_slug / "feedback" / "day2-velvethammer.md").exists()
    assert not (vh_res.bundle_dir / reg_slug / "feedback" / "day2-dragonfly.md").exists()
    assert (vh_res.bundle_dir / reg_slug / "briefings" / "pre_regatta.html").exists()
    assert "Dragonfly" not in (vh_res.bundle_dir / reg_slug / "briefings" / "index.html").read_text(encoding="utf-8")
    _assert_no_broken_local_links(vh_res.bundle_dir)

    # CLI end-to-end check
    rc = export_main(
        [
            "--regattas-dir",
            str(regattas_dir),
            "--output-dir",
            str(tmp_path / "dist_cli"),
            "--boat-name",
            "Dragonfly",
            "--project-name",
            "my-dragonfly-site",
        ]
    )
    assert rc == 0
    assert (tmp_path / "dist_cli" / "dragonfly" / "index.html").exists()


def test_cloudflare_project_name_sanitization():
    assert cloudflare_project_name("velvet_hammer") == "velvet-hammer-briefings"
    assert cloudflare_project_name("Dragonfly") == "dragonfly-briefings"
    assert cloudflare_project_name("J/105 #343", suffix="site") == "j-105-343-site"


def test_workspace_boat_hosting_configs_and_deploy_command(monkeypatch, tmp_path: Path):
    vh_hosting = resolve_boat_hosting("velvet_hammer", boat_name_hint="Velvet Hammer")
    df_hosting = resolve_boat_hosting("dragonfly", boat_name_hint="Dragonfly")
    assert vh_hosting is not None
    assert vh_hosting.project_name == "velvet-hammer-briefings"
    assert vh_hosting.branch == "dev"
    assert vh_hosting.production_url == "https://velvet-hammer-briefings.pages.dev"

    assert df_hosting is not None
    assert df_hosting.project_name == "dragonfly-briefings"
    assert df_hosting.branch == "dev"
    assert df_hosting.production_url == "https://dragonfly-briefings.pages.dev"

    captured: list[list[str]] = []

    def fake_run(cmd):
        captured.append(list(cmd))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("src.export_boat_site.subprocess.run", fake_run)
    res = BoatSiteExportResult(
        boat_slug="velvet_hammer",
        boat_name="Velvet Hammer",
        bundle_dir=tmp_path / "velvet_hammer",
        project_name=vh_hosting.project_name,
        branch=vh_hosting.branch,
        production_url=vh_hosting.production_url,
        regattas_count=1,
        briefings_count=1,
        files_count=5,
        total_bytes=1024,
    )
    rc = deploy_to_cloudflare_pages(res)
    assert rc == 0
    assert captured == [
        [
            "npx",
            "wrangler",
            "pages",
            "deploy",
            str(tmp_path / "velvet_hammer"),
            "--project-name",
            "velvet-hammer-briefings",
            "--branch",
            "dev",
        ]
    ]
