from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from src.agent.briefing_agent import MorningBriefingAgent
from src.briefing.scheduler import BriefingRequest
from src.manage_boats import main as manage_boats_main
from src.models.boat import (
    BaseRigSetup,
    BoatConfig,
    ConditionPatternRule,
    RigSettingEntry,
    SailSelectionRule,
    TuningGuideConfig,
    TuningGuideProfile,
    WindConditionSetup,
)
from src.models.briefing import (
    BoatSetupCommentaryDraft,
    EventPageMetadata,
    LogisticsChecklist,
    RaceDaySchedule,
    RegattaBriefing,
    RegattaBriefingSynthesis,
    RegattaSummary,
    ResultsExtractionResult,
    VenueLocation,
    WeatherBriefing,
    WeatherTimelineStep,
)
from src.models.regatta import EventDocument, RegattaExtractionResult, RegattaInput, load_regattas_from_csv
from src.providers.base import RegattaProvider
from src.render.briefing_renderer import write_briefing_outputs
from src.tools.boats import discover_boat_configs, resolve_boat_config, resolve_tuning_guide_pdf_path
from src.tools.tuning import (
    analyze_forecast_wind_patterns,
    convert_tuning_guide_pdf_to_markdown,
    extract_tuning_guide_profile,
    match_tuning_guide_to_forecast,
    tuning_cache_dir,
)
from src.weather.base import WeatherFetchResult, WeatherProvider, degrees_to_cardinal

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _make_doyle_profile() -> TuningGuideProfile:
    return TuningGuideProfile(
        title="Doyle Sailmakers J/105 Tuning Guide",
        boat_class="J/105",
        sailmaker="Doyle Sailmakers",
        rig_gauge_type="Loos Gauge",
        available_hull_variants=["New Scrim Boats", "Old Pre-Scrim Boats"],
        available_sail_suites=[],
        source_pdf="DOYLEJ105TuningGuide.pdf",
        base_rig_setup=BaseRigSetup(
            mast_butt="9 5/8 inches aft of bulkhead",
            forestay_length="13,035mm max length",
            mast_rake="Maximum rake",
            pre_bend="Straight mast / no pre-bend",
            base_shroud_settings=[
                RigSettingEntry(control="Uppers (V1)", setting="48"),
                RigSettingEntry(control="Intermediates (D2)", setting="14"),
                RigSettingEntry(control="Lowers (D1)", setting="Hand tight"),
            ],
            preparation_notes=["Mark jib halyard at stopper plus two 2-inch marks."],
        ),
        sail_selection_rules=[
            SailSelectionRule(
                sail_or_suite="Light Top Full-Length Batten (Class Radial Main)",
                wind_min_kts=0.0,
                wind_max_kts=10.0,
                conditions="Light air <= 10 kt",
                notes="Use light top batten in 10 knots and under.",
                source_section="Installing Your New Doyle Sails (p. 6)",
            ),
            SailSelectionRule(
                sail_or_suite="Heavy Top Full-Length Batten (Class Radial Main)",
                wind_min_kts=10.0,
                wind_max_kts=None,
                conditions="Winds over 10 knots",
                notes="Switch to heavy top full-length batten above 10 knots.",
                source_section="Installing Your New Doyle Sails (p. 6)",
            ),
        ],
        wind_profiles=[
            WindConditionSetup(
                band_name="Light",
                wind_min_kts=2.0,
                wind_max_kts=10.0,
                hull_variant="New Scrim Boats",
                sail_suite="All",
                rig_settings=[
                    RigSettingEntry(control="Uppers", setting="38"),
                    RigSettingEntry(control="Intermediates", setting="9"),
                    RigSettingEntry(control="Lowers", setting='6" circles'),
                    RigSettingEntry(control="Headstay Sag", setting='10"'),
                ],
                mainsail_setup=[
                    RigSettingEntry(control="Halyard", setting="Slight wrinkles in luff"),
                    RigSettingEntry(control="Cunningham", setting="None below 10 kt"),
                    RigSettingEntry(control="Backstay", setting="Slack"),
                ],
                jib_setup=[
                    RigSettingEntry(control="Jib Halyard", setting="Slight wrinkles in luff"),
                    RigSettingEntry(control="Jib Lead", setting="Forward for fuller entry"),
                ],
                downwind_setup=[
                    RigSettingEntry(control="Spinnaker Tack Line", setting='0" to 6"'),
                ],
                crew_weight_placement="Weight forward and leeward to induce slight heel.",
                source_section="Rig Settings (p. 5)",
            ),
            WindConditionSetup(
                band_name="Light",
                wind_min_kts=2.0,
                wind_max_kts=10.0,
                hull_variant="Old Pre-Scrim Boats",
                sail_suite="All",
                rig_settings=[
                    RigSettingEntry(control="Uppers", setting="47"),
                    RigSettingEntry(control="Intermediates", setting="17"),
                    RigSettingEntry(control="Lowers", setting="snug"),
                    RigSettingEntry(control="Headstay Sag", setting='10"'),
                ],
                source_section="Rig Settings (p. 5)",
            ),
            WindConditionSetup(
                band_name="Medium",
                wind_min_kts=10.0,
                wind_max_kts=20.0,
                hull_variant="New Scrim Boats",
                sail_suite="All",
                rig_settings=[
                    RigSettingEntry(control="Uppers", setting="48"),
                    RigSettingEntry(control="Intermediates", setting="14"),
                    RigSettingEntry(control="Lowers", setting="hand tight"),
                    RigSettingEntry(control="Headstay Sag", setting='6"'),
                ],
                mainsail_setup=[
                    RigSettingEntry(control="Cunningham", setting="Snug to remove wrinkles"),
                    RigSettingEntry(control="Backstay", setting='Add 1" per 2-3 kt above 12 kt'),
                ],
                crew_weight_placement="Full hiking on the rail.",
                source_section="Rig Settings (p. 5)",
            ),
            WindConditionSetup(
                band_name="Heavy",
                wind_min_kts=20.0,
                wind_max_kts=None,
                hull_variant="New Scrim Boats",
                sail_suite="All",
                rig_settings=[
                    RigSettingEntry(control="Uppers", setting="51"),
                    RigSettingEntry(control="Intermediates", setting="21"),
                    RigSettingEntry(control="Lowers", setting="12"),
                    RigSettingEntry(control="Headstay Sag", setting='6"'),
                ],
                source_section="Rig Settings (p. 5)",
            ),
        ],
        condition_patterns=[
            ConditionPatternRule(
                pattern_type="building_breeze",
                title="Building Breeze Halyard & Backstay Progression",
                trigger_description="Wind builds consistently across the beat or race day",
                setup_adjustments=[
                    "Tighten main halyard for the next upwind leg if breeze builds consistently.",
                    'Add ~1" backstay per 2-3 knots above 12 knots and crank cunningham to prevent draft moving aft.',
                ],
                source_section="Mainsail Trim - Upwind (p. 6-7)",
            ),
            ConditionPatternRule(
                pattern_type="gusty_puffy",
                title="Puffs & Lulls Halyard/Cunningham & Traveler Play",
                trigger_description="Puffy or gusty upwind conditions",
                setup_adjustments=[
                    "Set main halyard tension for the lulls and play cunningham as breeze builds in puffs.",
                    "Use traveler to depower in puffs; avoid vang sheeting except in survival conditions.",
                ],
                source_section="Mainsail Trim - Upwind (p. 6-7)",
            ),
            ConditionPatternRule(
                pattern_type="speed_threshold",
                title="Heavy Top Batten Above 10 Knots",
                trigger_description="Winds above 10 knots",
                wind_min_kts=10.0,
                wind_max_kts=None,
                setup_adjustments=["Install the heavy top full-length batten in winds over 10 knots."],
                source_section="Class Radial Mainsail (p. 6)",
            ),
            ConditionPatternRule(
                pattern_type="chop_or_waves",
                title="Light Air with Chop / Lump",
                trigger_description="Light air with lump/chop",
                wind_min_kts=0.0,
                wind_max_kts=12.0,
                setup_adjustments=["Open top batten ~5 degrees and keep top telltale flying continuously."],
                source_section="Mainsail Trim - Sheet Tension (p. 6)",
            ),
        ],
    )


def _make_north_profile() -> TuningGuideProfile:
    return TuningGuideProfile(
        title="North Sails J/105 Tuning Guide",
        boat_class="J/105",
        sailmaker="North Sails",
        rig_gauge_type="Loos RT-10 Rod Gauge",
        available_hull_variants=[],
        available_sail_suites=["AP Sails", "Heavy Air Sails"],
        source_pdf="J105_TuningGuide_13xx_north.pdf",
        base_rig_setup=BaseRigSetup(
            mast_butt="25cm from bulkhead",
            forestay_length="Max length up to 20 knots",
            base_shroud_settings=[
                RigSettingEntry(control="V1 Caps (AP / HA)", setting="35 / 55"),
                RigSettingEntry(control="D2 Intermediates (AP / HA)", setting="10 / 25"),
                RigSettingEntry(control="D1 Lowers (AP / HA)", setting="0 (10cm play) / Hand Tight"),
            ],
        ),
        sail_selection_rules=[
            SailSelectionRule(
                sail_or_suite="AP Sails",
                wind_min_kts=0.0,
                wind_max_kts=15.0,
                conditions="Light to medium breeze",
                notes="Primary all-purpose upwind suite up to ~15 knots.",
                source_section="QuickTune (p. 23)",
            ),
            SailSelectionRule(
                sail_or_suite="Heavy Air Sails",
                wind_min_kts=14.0,
                wind_max_kts=None,
                conditions="Medium-heavy to heavy breeze",
                notes="Flatter heavy air suite for 14+ knots and choppy/breezy conditions.",
                source_section="QuickTune (p. 23)",
            ),
        ],
        wind_profiles=[
            WindConditionSetup(
                band_name="Light/Medium",
                wind_min_kts=6.0,
                wind_max_kts=10.0,
                hull_variant="All",
                sail_suite="AP Sails",
                rig_settings=[
                    RigSettingEntry(control="V1 Caps", setting="-1 Turn"),
                    RigSettingEntry(control="D2 Intermediates", setting="-1.5 Turns"),
                    RigSettingEntry(control="D1 Lowers", setting="-1 Turn"),
                ],
                source_section="QuickTune (p. 23)",
            ),
            WindConditionSetup(
                band_name="Medium",
                wind_min_kts=10.0,
                wind_max_kts=14.0,
                hull_variant="All",
                sail_suite="AP Sails",
                rig_settings=[RigSettingEntry(control="V1 Caps", setting="35 (Base)")],
                source_section="QuickTune (p. 23)",
            ),
            WindConditionSetup(
                band_name="Medium/Heavy",
                wind_min_kts=14.0,
                wind_max_kts=18.0,
                hull_variant="All",
                sail_suite="AP Sails",
                rig_settings=[RigSettingEntry(control="V1 Caps", setting="+1.5 Turns")],
                source_section="QuickTune (p. 23)",
            ),
            WindConditionSetup(
                band_name="Medium/Heavy",
                wind_min_kts=14.0,
                wind_max_kts=18.0,
                hull_variant="All",
                sail_suite="Heavy Air Sails",
                rig_settings=[RigSettingEntry(control="V1 Caps", setting="55 (Base) +1.5 Turns")],
                source_section="QuickTune (p. 23)",
            ),
            WindConditionSetup(
                band_name="Heavy",
                wind_min_kts=18.0,
                wind_max_kts=None,
                hull_variant="All",
                sail_suite="Heavy Air Sails",
                rig_settings=[RigSettingEntry(control="V1 Caps", setting="65 (+5 Turns)")],
                source_section="QuickTune (p. 23)",
            ),
        ],
    )


def _make_weather_timeline(
    speeds: list[float],
    gusts: list[float | None],
    degs: list[int],
    first_warning_time: str = "12:00 EST",
) -> WeatherBriefing:
    tz = ZoneInfo("America/New_York")
    base = datetime(2026, 11, 29, 11, 0, tzinfo=tz)
    steps: list[WeatherTimelineStep] = []
    for i, spd in enumerate(speeds):
        dt = base + timedelta(minutes=30 * i)
        steps.append(
            WeatherTimelineStep(
                timestamp=dt.isoformat(),
                local_time_label=dt.strftime("%H:%M EST"),
                wind_speed_kts=spd,
                wind_gust_kts=gusts[i],
                wind_deg=degs[i],
                wind_cardinal=degrees_to_cardinal(degs[i]),
                temp_f=48.0,
                temp_c=8.9,
            )
        )
    return WeatherBriefing(
        target_date="2026-11-29",
        first_warning_time=first_warning_time,
        timezone="America/New_York",
        timeline=steps,
        wind_range_kts=f"{min(speeds):.1f}–{max(speeds):.1f} kt",
    )


def test_workspace_velvet_hammer_config_and_regattas_csv():
    assert (PROJECT_ROOT / "boats" / "_template" / "config.json").exists()
    assert (PROJECT_ROOT / "boats" / "velvet_hammer" / "config.json").exists()

    regattas = load_regattas_from_csv(PROJECT_ROOT / "regattas.csv")
    assert regattas[0].regatta_id == "50577"
    assert regattas[0].boat_class == "J/105"
    assert regattas[0].boat_name == "Velvet Hammer"

    # Template folder must be ignored by discovery
    discovered, warnings = discover_boat_configs(PROJECT_ROOT / "boats")
    assert not warnings
    names = [cfg.boat_name for _, cfg in discovered]
    assert "Velvet Hammer" in names
    assert "Example Boat" not in names

    cfg, cfg_path, res_warnings = resolve_boat_config(
        regattas[0].boat_name, regattas[0].boat_class, boats_dir=PROJECT_ROOT / "boats"
    )
    assert cfg is not None
    assert cfg_path is not None
    assert not res_warnings
    assert cfg.tuning_guide is not None
    assert cfg.tuning_guide.sail_selection_mode == "auto_by_wind"
    pdf_path = resolve_tuning_guide_pdf_path(cfg, cfg_path, PROJECT_ROOT)
    assert pdf_path is not None and pdf_path.name == "VH_J105_Tuning_Guide.md"


def test_markdown_tuning_guide_conversion_and_cache_invalidation(tmp_path: Path):
    vh_guide = PROJECT_ROOT / "boats" / "velvet_hammer" / "VH_J105_Tuning_Guide.md"
    assert vh_guide.exists()

    cache_dir = tmp_path / "cache"
    md_path, body, sha, cache_hit, warnings = convert_tuning_guide_pdf_to_markdown(vh_guide, cache_dir)
    assert md_path.exists()
    assert not cache_hit
    assert warnings == []
    assert len(sha) == 64
    assert "Upper `87.5 / 87`" in body
    assert "`+4` total from Base" in body

    # Second call hits cache
    md_path2, body2, sha2, cache_hit2, warnings2 = convert_tuning_guide_pdf_to_markdown(vh_guide, cache_dir)
    assert md_path2 == md_path
    assert sha2 == sha
    assert cache_hit2 is True
    assert warnings2 == []
    assert body2 == body

    # Editing a markdown tuning guide changes SHA-256 and creates a fresh cache entry
    editable = tmp_path / "custom_guide.md"
    editable.write_text("# Custom Guide\n\nBase: 34 / 9 / 6\" circles.\n", encoding="utf-8")
    p1, _, sha_v1, hit1, _ = convert_tuning_guide_pdf_to_markdown(editable, cache_dir)
    assert hit1 is False
    editable.write_text("# Custom Guide\n\nBase: 35 / 10 / 6\" circles.\n", encoding="utf-8")
    p2, body_v2, sha_v2, hit2, _ = convert_tuning_guide_pdf_to_markdown(editable, cache_dir)
    assert hit2 is False
    assert sha_v2 != sha_v1
    assert p2 != p1
    assert "Base: 35 / 10" in body_v2


def test_boat_linking_rules_blank_disambiguation_and_missing(tmp_path: Path):
    boats_dir = tmp_path / "boats"
    (boats_dir / "_template").mkdir(parents=True)
    (boats_dir / "_template" / "config.json").write_text(
        BoatConfig(boat_name="Velvet Hammer", boat_class="J/105").model_dump_json(),
        encoding="utf-8",
    )
    (boats_dir / "_cache").mkdir(parents=True)

    # Blank boat_name -> no config linked, zero warnings
    cfg, path, warns = resolve_boat_config(None, "J/105", boats_dir=boats_dir)
    assert cfg is None and path is None and warns == []
    cfg2, path2, warns2 = resolve_boat_config("   ", "J/105", boats_dir=boats_dir)
    assert cfg2 is None and path2 is None and warns2 == []

    # Missing config -> graceful warning
    cfg3, path3, warns3 = resolve_boat_config("Patriot", "J/105", boats_dir=boats_dir)
    assert cfg3 is None and path3 is None
    assert any("No boat configuration found" in w for w in warns3)

    # Same boat name across two classes -> class disambiguates
    (boats_dir / "j105_patriot").mkdir()
    (boats_dir / "j105_patriot" / "config.json").write_text(
        BoatConfig(
            boat_name="Patriot",
            boat_class="J/105",
            tuning_guide=TuningGuideConfig(pdf_path="working/DOYLEJ105TuningGuide.pdf"),
        ).model_dump_json(),
        encoding="utf-8",
    )
    (boats_dir / "j70_patriot").mkdir()
    (boats_dir / "j70_patriot" / "config.json").write_text(
        BoatConfig(
            boat_name="Patriot",
            boat_class="J/70",
            tuning_guide=TuningGuideConfig(pdf_path="working/J105_TuningGuide_13xx_north.pdf"),
        ).model_dump_json(),
        encoding="utf-8",
    )

    m1, _, w1 = resolve_boat_config("patriot", "j105", boats_dir=boats_dir)
    assert m1 is not None and m1.boat_class == "J/105" and not w1

    m2, _, w2 = resolve_boat_config("Patriot", "J/70", boats_dir=boats_dir)
    assert m2 is not None and m2.boat_class == "J/70" and not w2

    # Unmatched class warns and refuses wrong-class linkage
    m3, _, w3 = resolve_boat_config("Patriot", "Melges 24", boats_dir=boats_dir)
    assert m3 is None and any("does not match regatta boat_class" in w for w in w3)


def test_real_j105_pdfs_markdown_conversion_and_profile_caching(tmp_path: Path):
    cache_dir = tuning_cache_dir(tmp_path / "boats")
    doyle_pdf = PROJECT_ROOT / "working" / "DOYLEJ105TuningGuide.pdf"
    north_pdf = PROJECT_ROOT / "working" / "J105_TuningGuide_13xx_north.pdf"

    # Stage A deterministic PDF -> Markdown for both real example PDFs
    d_md_path, d_body, d_sha, d_hit1, d_warns = convert_tuning_guide_pdf_to_markdown(doyle_pdf, cache_dir)
    assert d_md_path.exists()
    assert not d_hit1
    assert not d_warns
    assert "DOYLE SAILMAKERS" in d_body.upper()
    assert len(d_sha) == 64

    # Second call hits Markdown cache
    _, _, d_sha2, d_hit2, _ = convert_tuning_guide_pdf_to_markdown(doyle_pdf, cache_dir)
    assert d_hit2 is True and d_sha2 == d_sha

    n_md_path, n_body, _, _, n_warns = convert_tuning_guide_pdf_to_markdown(north_pdf, cache_dir)
    assert n_md_path.exists() and not n_warns
    assert "QuickTune" in n_body

    # Stage B structured extraction + SHA-256 JSON caching with mocked Gemini client
    call_count = {"n": 0}
    sample_profile = _make_doyle_profile()

    class _FakeModels:
        def generate_content(self, *, model, contents, config):
            call_count["n"] += 1
            return SimpleNamespace(text=sample_profile.model_dump_json())

    fake_client = SimpleNamespace(models=_FakeModels())
    prof1, json_path, _, hit1, _ = extract_tuning_guide_profile(
        doyle_pdf, cache_dir, boat_class_hint="J/105", sailmaker_hint="Doyle Sailmakers", client=fake_client
    )
    assert hit1 is False
    assert call_count["n"] == 1
    assert json_path.exists()
    assert prof1.pdf_sha256 == d_sha
    assert "T" in prof1.extracted_at

    # Second call reuses JSON cache -> 0 additional LLM calls
    prof2, _, _, hit2, _ = extract_tuning_guide_profile(
        doyle_pdf, cache_dir, boat_class_hint="J/105", client=fake_client
    )
    assert hit2 is True
    assert call_count["n"] == 1
    assert prof2.title == prof1.title

    # refresh=True re-runs extraction
    _, _, _, hit3, _ = extract_tuning_guide_profile(
        doyle_pdf, cache_dir, boat_class_hint="J/105", client=fake_client, refresh=True
    )
    assert hit3 is False
    assert call_count["n"] == 2


def test_deterministic_wind_pattern_detection_and_doyle_matching():
    # 1. Building + gusty + veering breeze (7 -> 14 kt, gusts 19 kt, 300 -> 325 deg)
    wb_build = _make_weather_timeline(
        speeds=[7.0, 8.0, 9.0, 10.5, 12.0, 13.5, 14.0],
        gusts=[9.0, 11.0, 13.0, 15.0, 17.0, 18.5, 19.0],
        degs=[300, 304, 308, 312, 316, 320, 325],
    )
    analysis = analyze_forecast_wind_patterns(wb_build)
    assert analysis.forecast_available is True
    assert analysis.wind_trend == "building"
    assert analysis.first_warning_wind_kts == 9.0
    pat_types = {p.pattern_type for p in analysis.detected_patterns}
    assert {"building_breeze", "gusty_puffy", "shifty_oscillating"}.issubset(pat_types)

    boat_cfg = BoatConfig(
        boat_name="Velvet Hammer",
        boat_class="J/105",
        tuning_guide=TuningGuideConfig(
            pdf_path="working/DOYLEJ105TuningGuide.pdf",
            sailmaker="Doyle Sailmakers",
            hull_variant="New Scrim Boats",
        ),
    )
    setup = match_tuning_guide_to_forecast(boat_cfg, _make_doyle_profile(), weather_briefing=wb_build)
    assert setup.forecast_matched is True
    assert setup.primary_band is not None
    assert setup.primary_band.band_name == "Light"
    assert setup.primary_band.hull_variant == "New Scrim Boats"
    assert any(b.band_name == "Medium" for b in setup.transition_bands)
    assert all(b.hull_variant == "New Scrim Boats" for b in setup.transition_bands)
    matched_titles = {m.matched_rule_title for m in setup.matched_patterns}
    assert "Building Breeze Halyard & Backstay Progression" in matched_titles
    assert "Puffs & Lulls Halyard/Cunningham & Traveler Play" in matched_titles
    assert "Heavy Top Batten Above 10 Knots" in matched_titles
    # Both light and heavy top batten rules overlap 7-19 kt envelope
    assert len(setup.recommended_sails) == 2

    # 2. Dying oscillating breeze (15 -> 7 kt, oscillating 295 -> 320 -> 298)
    wb_dying = _make_weather_timeline(
        speeds=[15.0, 14.0, 12.0, 10.5, 9.0, 7.5, 7.0],
        gusts=[16.0, 15.0, 13.0, 11.5, 10.0, 8.5, 8.0],
        degs=[295, 308, 320, 312, 300, 315, 298],
    )
    dying_analysis = analyze_forecast_wind_patterns(wb_dying)
    assert dying_analysis.wind_trend == "dying"
    assert any(p.pattern_type == "dying_breeze" for p in dying_analysis.detected_patterns)
    assert any(p.pattern_type == "shifty_oscillating" for p in dying_analysis.detected_patterns)

    # 3. Light sustained breeze with higher gusts (4.5-5.9 kt sustained, gusts 11.8 kt):
    #    Gusts must NOT pull in Medium 10-20 rig band or >10 kt Heavy Top Batten; gusts only trigger gusty_puffy trim!
    wb_light_gusty = _make_weather_timeline(
        speeds=[4.5, 5.0, 5.8, 5.5, 5.9, 5.2, 4.8],
        gusts=[9.0, 10.5, 11.8, 11.0, 11.5, 10.0, 9.5],
        degs=[24, 18, 12, 20, 35, 22, 15],
    )
    lg_setup = match_tuning_guide_to_forecast(boat_cfg, _make_doyle_profile(), weather_briefing=wb_light_gusty)
    assert lg_setup.primary_band is not None and lg_setup.primary_band.band_name == "Light"
    assert lg_setup.transition_bands == []
    assert [r.sail_or_suite for r in lg_setup.recommended_sails] == [
        "Light Top Full-Length Batten (Class Radial Main)"
    ]
    lg_pattern_titles = {m.matched_rule_title for m in lg_setup.matched_patterns}
    assert "Puffs & Lulls Halyard/Cunningham & Traveler Play" in lg_pattern_titles
    assert "Heavy Top Batten Above 10 Knots" not in lg_pattern_titles

    # 4. No forecast fallback -> Base Rig Setup & Quick-Tune Reference
    fallback = match_tuning_guide_to_forecast(boat_cfg, _make_doyle_profile(), weather_briefing=None)
    assert fallback.forecast_matched is False
    assert fallback.primary_band is None
    assert len(fallback.reference_bands) == 3  # Light, Medium, Heavy for New Scrim Boats
    assert fallback.base_rig_setup is not None and "13,035mm" in fallback.base_rig_setup.forestay_length
    assert "48-hour" in fallback.availability_note

    # 5. Explicit weather_unavailable_reason is surfaced instead of blaming the 48-hour window
    fallback_with_reason = match_tuning_guide_to_forecast(
        boat_cfg,
        _make_doyle_profile(),
        weather_briefing=None,
        weather_unavailable_reason="No target race date resolved for pre_day weather forecast.",
    )
    assert "No target race date resolved" in fallback_with_reason.availability_note
    assert "48-hour" not in fallback_with_reason.availability_note


def test_dynamic_wind_driven_sail_suite_selection_north_profile():
    """Boats carry both AP and Heavy Air sails; wind strength dynamically chooses the suite."""
    boat_cfg = BoatConfig(
        boat_name="Velvet Hammer",
        boat_class="J/105",
        tuning_guide=TuningGuideConfig(
            pdf_path="working/J105_TuningGuide_13xx_north.pdf",
            sailmaker="North Sails",
            sail_selection_mode="auto_by_wind",
        ),
    )
    north = _make_north_profile()

    # Light-medium breeze (7-11 kt) -> AP Sails selected
    wb_light = _make_weather_timeline(
        speeds=[7.5, 8.5, 9.5, 10.5, 11.0],
        gusts=[9.0, 10.0, 11.0, 12.0, 12.5],
        degs=[310, 312, 315, 314, 312],
    )
    light_setup = match_tuning_guide_to_forecast(boat_cfg, north, weather_briefing=wb_light)
    assert "AP Sails" in light_setup.sail_selection_summary
    assert "Heavy Air Sails" not in light_setup.sail_selection_summary
    assert light_setup.primary_band is not None and light_setup.primary_band.sail_suite == "AP Sails"

    # Heavy breeze (17-22 kt) -> Heavy Air Sails selected
    wb_heavy = _make_weather_timeline(
        speeds=[17.5, 18.5, 19.5, 21.0, 22.0],
        gusts=[21.0, 22.5, 24.0, 25.0, 26.0],
        degs=[320, 322, 320, 318, 320],
    )
    heavy_setup = match_tuning_guide_to_forecast(boat_cfg, north, weather_briefing=wb_heavy)
    assert "Heavy Air Sails" in heavy_setup.sail_selection_summary
    assert heavy_setup.primary_band is not None and heavy_setup.primary_band.sail_suite == "Heavy Air Sails"

    # Crossover breeze (12-16 kt, gusts 18 kt) -> crossover comparison between both suites
    wb_cross = _make_weather_timeline(
        speeds=[12.0, 13.0, 14.0, 15.0, 16.0],
        gusts=[14.0, 15.5, 16.5, 17.5, 18.0],
        degs=[315, 315, 318, 320, 320],
    )
    cross_setup = match_tuning_guide_to_forecast(boat_cfg, north, weather_briefing=wb_cross)
    assert "crossover" in cross_setup.sail_selection_summary.lower()
    all_suites = {cross_setup.primary_band.sail_suite} | {b.sail_suite for b in cross_setup.transition_bands}
    assert {"AP Sails", "Heavy Air Sails"}.issubset(all_suites)


class _StubRegattaProvider(RegattaProvider):
    provider_name = "yachtscoring"

    def __init__(self, md_path: Path):
        self._md_path = md_path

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
        return ResultsExtractionResult(regatta_id=regatta.regatta_id, provider=self.provider_name)


class _StubWeatherProvider(WeatherProvider):
    provider_name = "stub_owm"

    def __init__(self, weather: WeatherBriefing):
        self._weather = weather

    def fetch_race_day_forecast(self, **kwargs) -> WeatherFetchResult:
        wb = self._weather.model_copy(deep=True)
        if kwargs.get("forecast_context"):
            wb.forecast_context = str(kwargs["forecast_context"])
        return WeatherFetchResult(briefing=wb, cache_hit=True, api_calls_made=0)


def test_agent_and_renderer_boat_tuning_lifecycle(tmp_path: Path):
    boats_dir = tmp_path / "boats"
    vh_dir = boats_dir / "velvet_hammer"
    vh_dir.mkdir(parents=True)
    doyle_pdf = PROJECT_ROOT / "working" / "DOYLEJ105TuningGuide.pdf"
    (vh_dir / "config.json").write_text(
        BoatConfig(
            boat_name="Velvet Hammer",
            boat_class="J/105",
            tuning_guide=TuningGuideConfig(
                pdf_path=str(doyle_pdf),
                sailmaker="Doyle Sailmakers",
                hull_variant="New Scrim Boats",
            ),
        ).model_dump_json(indent=2),
        encoding="utf-8",
    )

    # Pre-seed tuning cache so agent test runs 100% offline
    cache_dir = tuning_cache_dir(boats_dir)
    _, _, pdf_sha, _, _ = convert_tuning_guide_pdf_to_markdown(doyle_pdf, cache_dir)
    prof = _make_doyle_profile()
    prof.pdf_sha256 = pdf_sha
    prof.extracted_at = datetime.now().astimezone().isoformat()
    (cache_dir / f"{doyle_pdf.stem}_{pdf_sha[:12]}.json").write_text(
        prof.model_dump_json(indent=2), encoding="utf-8"
    )

    md_path = tmp_path / "SI.md"
    md_path.write_text("Annapolis Yacht Club. 38° 58.42' N, 076° 28.87' W. VHF 71.", encoding="utf-8")
    provider = _StubRegattaProvider(md_path)
    regatta_dir = tmp_path / "regattas" / "50577_test"
    race_days = [
        RaceDaySchedule(
            day_number=1,
            date="2026-11-29",
            day_of_week="Sunday",
            first_warning_time="12:00 EST",
            scheduled_races=2,
        )
    ]
    weather = _make_weather_timeline(
        speeds=[8.0, 9.5, 11.0, 12.5, 14.0],
        gusts=[10.0, 13.0, 15.0, 17.5, 19.0],
        degs=[310, 315, 320, 325, 330],
    )
    weather_provider = _StubWeatherProvider(weather)
    as_of = datetime(2026, 11, 29, 7, 30, tzinfo=ZoneInfo("America/New_York"))

    def _run(regatta: RegattaInput, req: BriefingRequest, run_as_of: datetime = as_of):
        captured = {"tools": [], "stage2_prompt": ""}
        draft = RegattaBriefingSynthesis(
            regatta_id=regatta.regatta_id,
            regatta_name=regatta.name,
            event_url=provider.event_url(regatta),
            phase=req.phase,
            generated_at=run_as_of.isoformat(),
            target_date=req.target_date,
            day_number=req.day_number,
            total_race_days=1,
            boat_class_focus=regatta.boat_class,
            boat_name_focus=regatta.boat_name,
            headline=f"{req.phase} Briefing — J/105",
            executive_summary="Building puffy NW breeze across the Severn River race window.",
            regatta_summary=RegattaSummary(
                regatta_name=regatta.name,
                start_date="2026-11-29",
                end_date="2026-11-29",
                race_days=race_days,
                venue=VenueLocation(
                    venue_name="Annapolis Yacht Club",
                    latitude=38.9737,
                    longitude=-76.4811,
                    coordinate_source="document",
                    timezone="America/New_York",
                ),
                eligible_classes=["J/105"],
            ),
            boat_setup_commentary=BoatSetupCommentaryDraft(
                setup_headline="Start at Light/Medium transition tune with heavy top batten ready as breeze builds past 10 kt.",
                dock_out_rig_plan=["Verify Uppers 38->48 readiness and heavy top full-length batten."],
                on_water_transition_plan=["Set halyard for lulls and play cunningham/traveler in 17-19 kt puffs."],
                sail_and_crew_setup=["Full rail hiking as breeze builds above 11 kt."],
            ),
            next_day_logistics=LogisticsChecklist(vhf_channels=["VHF Ch 71"]),
            action_items=["Verify rig tension and heavy top batten before dock-out."],
        )

        class _FakeModels:
            def generate_content(self, *, model, contents, config):
                for t in config.tools or []:
                    for fd in t.function_declarations or []:
                        captured["tools"].append(fd.name)
                return SimpleNamespace(function_calls=[], candidates=[], text="Research notes.")

            def generate_content_stream(self, *, model, contents, config):
                captured["stage2_prompt"] = str(contents)
                yield SimpleNamespace(text=draft.model_dump_json())

        agent = MorningBriefingAgent(
            model="gemini-3.6-flash",
            client=SimpleNamespace(models=_FakeModels()),
            weather_provider=weather_provider,
            boats_dir=boats_dir,
        )
        briefing = agent.generate_briefing(
            regatta, provider, regatta_dir, req, race_days=race_days, as_of=run_as_of
        )
        return briefing, captured

    reg_with_boat = RegattaInput(
        regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name="Velvet Hammer"
    )
    reg_no_boat = RegattaInput(
        regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name=None
    )

    # 1. pre_day with boat_name -> forecast-matched boat_setup_briefing attached
    br_pre, cap_pre = _run(
        reg_with_boat, BriefingRequest(phase="pre_day", day_number=1, target_date="2026-11-29")
    )
    assert "get_boat_tuning_setup" in cap_pre["tools"]
    assert br_pre.boat_setup_briefing is not None
    assert br_pre.boat_setup_briefing.forecast_matched is True
    assert br_pre.boat_setup_briefing.primary_band is not None
    assert br_pre.boat_setup_briefing.setup_headline.startswith("Start at Light/Medium")
    assert any("Boat Tuning Guide (Velvet Hammer)" in s for s in br_pre.sources_used)

    # Render outputs and verify Markdown/HTML/JSON
    out_paths = write_briefing_outputs(br_pre, regatta_dir / "briefings", stem="day_01_2026-11-29_pre_day")
    loaded = RegattaBriefing.model_validate_json(out_paths["json"].read_text(encoding="utf-8"))
    assert loaded.boat_setup_briefing is not None and loaded.boat_setup_briefing.forecast_matched is True
    md_txt = out_paths["md"].read_text(encoding="utf-8")
    assert "## Boat Setup & Tuning — Velvet Hammer (J/105) (Forecast-Matched)" in md_txt
    assert md_txt.index("## Race Day 1 Forecast") < md_txt.index("## Boat Setup & Tuning") < md_txt.index("## Racer Action Checklist")
    html_txt = out_paths["html"].read_text(encoding="utf-8")
    assert 'id="boat-setup-briefing"' in html_txt
    assert "Forecast-Matched" in html_txt
    assert "Heavy Top Batten Above 10 Knots" in html_txt
    assert "quick_tune_html" in out_paths and out_paths["quick_tune_html"].exists()
    assert "tuning_patterns_html" in out_paths and out_paths["tuning_patterns_html"].exists()
    assert "quick_tune_reference.html?from=day_01_2026-11-29_pre_day.html" in html_txt
    assert "day_01_2026-11-29_pre_day_tuning_patterns.html?from=day_01_2026-11-29_pre_day.html" in html_txt
    assert "Forecast Evidence:" not in html_txt
    tp_html = out_paths["tuning_patterns_html"].read_text(encoding="utf-8")
    assert 'id="tuning-patterns"' in tp_html
    assert "Heavy Top Batten Above 10 Knots" in tp_html
    assert "Forecast Evidence:" in tp_html
    assert "Matched Wind-Condition Rig &amp; Trim Summary" in html_txt
    assert "Sail &amp; Batten Selection:" in html_txt
    assert "Sail &amp; Batten Selection by Wind Strength" not in html_txt
    assert "Shroud Settings:" in html_txt
    assert "Halyard:" in html_txt
    assert "Tack Line:" in html_txt
    assert "Crew Weight:" in html_txt
    assert "Matches:" in html_txt
    assert "quick_tune_reference.html?from=day_01_2026-11-29_pre_day.html#band-light-new-scrim-boats-all" in html_txt
    assert "quick_tune_reference.html?from=day_01_2026-11-29_pre_day.html#band-medium-new-scrim-boats-all" in html_txt
    assert "Base Shroud Settings:" in html_txt
    assert "Uppers (V1):" in html_txt
    for static_lbl in ("Mast Butt:", "Forestay:", "Rake:", "Pre-Bend:"):
        assert static_lbl not in html_txt
    qt_html = out_paths["quick_tune_html"].read_text(encoding="utf-8")
    assert "<!-- quick-tune-fingerprint:" in qt_html
    assert 'id="quick-tune-table"' in qt_html
    assert 'id="band-light-new-scrim-boats-all"' in qt_html
    assert 'id="band-medium-new-scrim-boats-all"' in qt_html
    assert "13,035mm max length" in qt_html
    assert "9 5/8 inches aft of bulkhead" in qt_html

    # 2. pre_day WITHOUT boat_name -> tool NOT declared and boat_setup_briefing is None
    br_noboat, cap_noboat = _run(
        reg_no_boat, BriefingRequest(phase="pre_day", day_number=1, target_date="2026-11-29")
    )
    assert "get_boat_tuning_setup" not in cap_noboat["tools"]
    assert br_noboat.boat_setup_briefing is None

    # 3. end_of_day WITH boat_name -> tool NOT declared and boat_setup_briefing forced None
    br_eod, cap_eod = _run(
        reg_with_boat, BriefingRequest(phase="end_of_day", day_number=1, target_date="2026-11-29")
    )
    assert "get_boat_tuning_setup" not in cap_eod["tools"]
    assert br_eod.boat_setup_briefing is None

    # 4. pre_regatta WITH boat_name -> tool NOT declared and boat_setup_briefing omitted
    far_as_of = datetime(2026, 11, 20, 8, 0, tzinfo=ZoneInfo("America/New_York"))
    br_prereg, cap_prereg = _run(
        reg_with_boat, BriefingRequest(phase="pre_regatta", target_date="2026-11-29"), run_as_of=far_as_of
    )
    assert "get_boat_tuning_setup" not in cap_prereg["tools"]
    assert br_prereg.boat_setup_briefing is None
    prereg_paths = write_briefing_outputs(br_prereg, regatta_dir / "briefings", stem="pre_regatta")
    prereg_md = prereg_paths["md"].read_text(encoding="utf-8")
    assert "## Boat Setup & Tuning" not in prereg_md
    assert "Base Rig & Quick-Tune Reference" not in prereg_md
    prereg_html = prereg_paths["html"].read_text(encoding="utf-8")
    assert 'id="boat-setup-briefing"' not in prereg_html
    assert "quick_tune_reference.html?from=pre_regatta.html" not in prereg_html
    assert "quick_tune_html" not in prereg_paths
    hub_html = prereg_paths["hub"].read_text(encoding="utf-8")
    assert "quick_tune_reference.html?from=pre_regatta.html" not in hub_html
    assert "quick_tune_reference.html?from=day_01_2026-11-29_pre_day.html" in hub_html

    # 5. pre_day > 48h out -> Base Reference Mode fallback & shared Quick-Tune page reused untouched
    br_pre_far, cap_pre_far = _run(
        reg_with_boat,
        BriefingRequest(phase="pre_day", day_number=1, target_date="2026-11-29"),
        run_as_of=far_as_of,
    )
    assert "get_boat_tuning_setup" in cap_pre_far["tools"]
    assert br_pre_far.boat_setup_briefing is not None
    assert br_pre_far.boat_setup_briefing.forecast_matched is False
    assert len(br_pre_far.boat_setup_briefing.reference_bands) == 3
    qt_mtime_before = out_paths["quick_tune_html"].stat().st_mtime_ns
    pre_far_paths = write_briefing_outputs(br_pre_far, regatta_dir / "briefings", stem="day_01_2026-11-29_pre_day_far")
    assert "Base Rig & Quick-Tune Reference" in pre_far_paths["md"].read_text(encoding="utf-8")
    pre_far_html = pre_far_paths["html"].read_text(encoding="utf-8")
    assert "Base Reference Mode" in pre_far_html
    assert "quick_tune_reference.html?from=day_01_2026-11-29_pre_day_far.html" in pre_far_html
    assert 'id="quick-tune-table"' not in pre_far_html
    # Static fingerprint matches -> quick_tune_reference.html was reused untouched (same mtime)
    assert pre_far_paths["quick_tune_html"].stat().st_mtime_ns == qt_mtime_before
    # Hub links to Quick-Tune Ref for pre_day
    hub_html_after = pre_far_paths["hub"].read_text(encoding="utf-8")
    assert "quick_tune_reference.html?from=day_01_2026-11-29_pre_day_far.html" in hub_html_after


def test_manage_boats_cli_init_and_list(tmp_path: Path):
    boats_dir = tmp_path / "boats"
    rc_init = manage_boats_main(
        [
            "--boats-dir",
            str(boats_dir),
            "init",
            "--boat-name",
            "Juggernaut",
            "--boat-class",
            "J/105",
            "--tuning-pdf",
            "working/J105_TuningGuide_13xx_north.pdf",
            "--sailmaker",
            "North Sails",
        ]
    )
    assert rc_init == 0
    assert (boats_dir / "juggernaut" / "config.json").exists()

    rc_list = manage_boats_main(["--boats-dir", str(boats_dir), "list"])
    assert rc_list == 0


def test_morning_briefing_cli_as_of_flag_parses_and_forwards():
    from src.morning_briefing import _parse_reference_datetime, build_arg_parser

    parser = build_arg_parser()
    args = parser.parse_args(
        [
            "--phase",
            "pre_day",
            "--day",
            "2",
            "--boat-name",
            "Velvet Hammer",
            "--as-of",
            "2026-11-22T10:15:00-05:00",
        ]
    )
    assert args.as_of == "2026-11-22T10:15:00-05:00"
    parsed = _parse_reference_datetime(args.as_of)
    assert parsed.year == 2026 and parsed.month == 11 and parsed.day == 22
    assert parsed.hour == 10 and parsed.minute == 15
    assert parsed.tzinfo is not None


def test_multi_boat_per_regatta_folder_strategy_and_selection(tmp_path: Path):
    from src.models.briefing import CompetitorFeedbackSection, CourseInfo, CourseMark
    from src.morning_briefing import select_regattas_for_run
    from src.render.briefing_renderer import write_master_hub

    # 1. Row selection for multiple boats in the same regatta
    csv_rows = [
        RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name="Velvet Hammer"),
        RegattaInput(regatta_id="50577", name="AYC Frostbite", boat_class="J/105", boat_name="Dragonfly"),
    ]
    all_selected = select_regattas_for_run(csv_rows, regatta_id="50577")
    assert [r.boat_name for r in all_selected] == ["Velvet Hammer", "Dragonfly"]

    only_dragonfly = select_regattas_for_run(csv_rows, regatta_id="50577", boat_name="dragonfly")
    assert [r.boat_name for r in only_dragonfly] == ["Dragonfly"]

    adhoc = select_regattas_for_run(csv_rows, regatta_id="50577", boat_name="Patriot")
    assert [r.boat_name for r in adhoc] == ["Patriot"]

    # 2. Folder isolation: Velvet Hammer (Doyle) + Dragonfly (North) share regatta briefings/courses
    output_root = tmp_path / "regattas"
    briefings_dir = output_root / "50577_AYC_Frostbite" / "briefings"
    wb = _make_weather_timeline(
        speeds=[8.0, 9.5, 11.0, 12.5, 14.0],
        gusts=[10.0, 13.0, 15.0, 17.5, 19.0],
        degs=[310, 315, 320, 325, 330],
    )
    vh_cfg = BoatConfig(
        boat_name="Velvet Hammer",
        boat_class="J/105",
        tuning_guide=TuningGuideConfig(pdf_path="DOYLEJ105TuningGuide.pdf", hull_variant="New Scrim Boats"),
    )
    df_cfg = BoatConfig(
        boat_name="Dragonfly",
        boat_class="J/105",
        tuning_guide=TuningGuideConfig(pdf_path="J105_TuningGuide_13xx_north.pdf"),
    )
    vh_setup = match_tuning_guide_to_forecast(vh_cfg, _make_doyle_profile(), weather_briefing=wb)
    df_setup = match_tuning_guide_to_forecast(df_cfg, _make_north_profile(), weather_briefing=wb)

    def _make_br(boat_name: str, setup):
        return RegattaBriefing(
            regatta_id="50577",
            regatta_name="AYC Frostbite",
            event_url="https://www.yachtscoring.com/emenu.cfm?eID=50577",
            phase="pre_day",
            generated_at="2026-11-27T10:30:00-05:00",
            target_date="2026-11-29",
            day_number=3,
            total_race_days=6,
            boat_class_focus="J/105",
            boat_name_focus=boat_name,
            headline=f"Day 3 Pre-Race — {boat_name}",
            executive_summary=f"Briefing tailored for {boat_name}.",
            regatta_summary=RegattaSummary(
                regatta_name="AYC Frostbite",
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
            ),
            weather_briefing=wb,
            boat_setup_briefing=setup,
            competitor_feedback=CompetitorFeedbackSection(
                scope="previous_days",
                days_covered=[1],
                submissions_count=1,
                source_files=["day1-feedback-velvethammer.md"],
                summary="Prior notes.",
            ),
            next_day_logistics=LogisticsChecklist(vhf_channels=["VHF Ch 71"]),
        )

    stem = "day_03_2026-11-29_pre_day"
    vh_paths = write_briefing_outputs(_make_br("Velvet Hammer", vh_setup), briefings_dir, stem=stem, boat_slug="velvet_hammer")
    df_paths = write_briefing_outputs(_make_br("Dragonfly", df_setup), briefings_dir, stem=stem, boat_slug="dragonfly")

    # Separate folders, separate Quick-Tune & Forecast Timeline pages, shared Courses page
    assert vh_paths["html"] == briefings_dir / "velvet_hammer" / f"{stem}.html"
    assert df_paths["html"] == briefings_dir / "dragonfly" / f"{stem}.html"
    assert vh_paths["forecast_timeline_html"] == briefings_dir / "velvet_hammer" / f"{stem}_forecast_timeline.html"
    assert df_paths["forecast_timeline_html"] == briefings_dir / "dragonfly" / f"{stem}_forecast_timeline.html"
    assert vh_paths["quick_tune_html"] == briefings_dir / "velvet_hammer" / "quick_tune_reference.html"
    assert df_paths["quick_tune_html"] == briefings_dir / "dragonfly" / "quick_tune_reference.html"
    assert vh_paths["courses_html"] == briefings_dir / "courses_marks_diagrams.html"
    assert df_paths["courses_html"] == briefings_dir / "courses_marks_diagrams.html"
    assert vh_paths["boat_hub"] == briefings_dir / "velvet_hammer" / "index.html"
    assert df_paths["boat_hub"] == briefings_dir / "dragonfly" / "index.html"

    # Separate tuning guides preserved with zero overwrite
    assert "Doyle Sailmakers" in vh_paths["quick_tune_html"].read_text(encoding="utf-8")
    assert "North Sails" in df_paths["quick_tune_html"].read_text(encoding="utf-8")

    # Relative paths adjusted for nested subfolder depth
    vh_html = vh_paths["html"].read_text(encoding="utf-8")
    assert "../courses_marks_diagrams.html?from=velvet_hammer/day_03_2026-11-29_pre_day.html" in vh_html
    assert f"{stem}_forecast_timeline.html?from={stem}.html" in vh_html
    assert "../../feedback/day1-feedback-velvethammer.md" in vh_html
    assert "../../../index.html" in vh_html
    assert "../index.html" in vh_html
    vh_md = vh_paths["md"].read_text(encoding="utf-8")
    assert "../../feedback/day1-feedback-velvethammer.md" in vh_md

    # Regatta hub lists BOTH boats with boat labels and subfolder paths
    hub_html = df_paths["hub"].read_text(encoding="utf-8")
    assert "Velvet Hammer" in hub_html and "Dragonfly" in hub_html
    assert "velvet_hammer/day_03_2026-11-29_pre_day.html" in hub_html
    assert "dragonfly/day_03_2026-11-29_pre_day.html" in hub_html
    assert f"velvet_hammer/{stem}_forecast_timeline.html?from={stem}.html" in hub_html
    assert f"dragonfly/{stem}_forecast_timeline.html?from={stem}.html" in hub_html
    assert "velvet_hammer/quick_tune_reference.html?from=day_03_2026-11-29_pre_day.html" in hub_html
    assert "dragonfly/quick_tune_reference.html?from=day_03_2026-11-29_pre_day.html" in hub_html

    # Master hub counts briefings inside boat subfolders
    master_hub = write_master_hub(output_root)
    assert "2 briefing(s)" in master_hub.read_text(encoding="utf-8")


def test_manage_boats_init_enroll_and_deploy_script(tmp_path: Path):
    import os
    from src.manage_boats import main as manage_boats_main
    from src.models.regatta import load_regattas_from_csv

    boats_dir = tmp_path / "boats"
    scripts_dir = tmp_path / "scripts"
    regattas_dir = tmp_path / "regattas"
    csv_path = tmp_path / "regattas.csv"
    csv_path.write_text(
        "regatta_id,name,provider,url,boat_class,boat_name\n"
        "2027-viper-winter-series-1,2027 Viper Winter Series 1,manual,https://www.regattanetwork.com/event/31919#_home,Viper 640,\n"
        "50577,2026/2027 AYC Frostbite Series 1,manual,https://www.yachtscoring.com/emenu/50577,,\n",
        encoding="utf-8",
    )

    # 1. One-command init + hosting + deploy script + regatta enrollment
    rc = manage_boats_main(
        [
            "--boats-dir",
            str(boats_dir),
            "init",
            "--boat-name",
            "Venom",
            "--boat-class",
            "Viper 640",
            "--sail-number",
            "USA 244",
            "--cf-project",
            "venom-briefings",
            "--cf-branch",
            "dev",
            "--create-deploy-script",
            "--scripts-dir",
            str(scripts_dir),
            "--regatta-id",
            "2027-viper-winter-series-1",
            "--input",
            str(csv_path),
            "--output-dir",
            str(regattas_dir),
        ]
    )
    assert rc == 0

    cfg_path = boats_dir / "venom" / "config.json"
    assert cfg_path.exists()
    cfg = BoatConfig.model_validate_json(cfg_path.read_text(encoding="utf-8"))
    assert cfg.boat_name == "Venom"
    assert cfg.boat_class == "Viper 640"
    assert cfg.sail_number == "USA 244"
    assert cfg.hosting is not None
    assert cfg.hosting.project_name == "venom-briefings"
    assert cfg.hosting.branch == "dev"
    assert cfg.hosting.production_url == "https://venom-briefings.pages.dev"

    deploy_sh = scripts_dir / "deploy_venom.sh"
    assert deploy_sh.exists()
    assert os.access(deploy_sh, os.X_OK)
    assert '--boat-name "Venom"' in deploy_sh.read_text(encoding="utf-8")

    # Per-boat tracking folders created inside regattas/<slug>/
    viper_dir = regattas_dir / "2027-viper-winter-series-1_2027_Viper_Winter_Series_1"
    assert (viper_dir / "feedback" / "venom").is_dir()
    assert (viper_dir / "feedback" / "venom" / "_feedback_template.md").exists()
    assert (viper_dir / "telemetry" / "venom").is_dir()
    assert (viper_dir / "briefings" / "venom").is_dir()

    rows = load_regattas_from_csv(csv_path)
    venom_rows = [r for r in rows if r.boat_name == "Venom"]
    assert len(venom_rows) == 1
    assert venom_rows[0].regatta_id == "2027-viper-winter-series-1"
    assert venom_rows[0].url == "https://www.regattanetwork.com/event/31919#_home"

    # 2. Enroll the existing boat in a second regatta (and verify idempotency on repeat run)
    for _ in range(2):
        rc2 = manage_boats_main(
            [
                "--boats-dir",
                str(boats_dir),
                "enroll",
                "--boat-name",
                "Venom",
                "--regatta-id",
                "50577",
                "--input",
                str(csv_path),
                "--output-dir",
                str(regattas_dir),
            ]
        )
        assert rc2 == 0

    rows_after = load_regattas_from_csv(csv_path)
    venom_50577 = [r for r in rows_after if r.boat_name == "Venom" and r.regatta_id == "50577"]
    assert len(venom_50577) == 1
    assert venom_50577[0].url == "https://www.yachtscoring.com/emenu/50577"
    ayc_dir = regattas_dir / "50577_20262027_AYC_Frostbite_Series_1"
    assert (ayc_dir / "feedback" / "venom").is_dir()
    assert (ayc_dir / "telemetry" / "venom").is_dir()
    assert (ayc_dir / "briefings" / "venom").is_dir()


