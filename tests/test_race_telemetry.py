"""Offline unit & integration tests for Spec 010: Vakaros Atlas Post-Race Telemetry."""

from __future__ import annotations

import json
import math
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.export_boat_site import collect_shared_briefings, export_boat_bundle
from src.models.briefing import (
    LogisticsChecklist,
    RegattaBriefing,
    RegattaBriefingSynthesis,
    RegattaSummary,
    VenueLocation,
)
from src.render.briefing_renderer import (
    build_race_telemetry_chart_data,
    render_briefing_html,
    render_briefing_markdown,
    telemetry_filename,
    write_briefing_outputs,
)
from src.render.track_map_renderer import render_race_track_map
from src.tools.telemetry import (
    analyze_vakaros_track,
    build_llm_telemetry_payload,
    find_sidecar_for_csv,
    inspect_vakaros_csv_date,
    load_race_telemetry_for_briefing,
    load_sidecar_config,
    parse_vakaros_csv,
)

REAL_DEC6_REGATTA = Path("regattas/50577_20262027_AYC_Frostbite_Series_1")
REAL_DEC6_CSV = REAL_DEC6_REGATTA / "telemetry/velvet_hammer/Robinson Atlas 12-6-2026.csv"


def _write_synthetic_vakaros_csv(path: Path, start_utc: datetime, duration_min: int = 20) -> None:
    """Create a realistic synthetic 2 Hz Vakaros CSV with a tack, reach leg, and gybe."""
    lines = ["timestamp,latitude,longitude,sog_kts,cog,hdg_true,heel,trim"]
    lat = 38.9760
    lon = -76.4780
    total_steps = duration_min * 120  # 2 Hz
    for i in range(total_steps):
        ts = start_utc + timedelta(seconds=i * 0.5)
        t_min = (i * 0.5) / 60.0
        if t_min < 5.0:
            hdg = 350.0
            cog = 344.0
            sog = 4.6
            heel = -10.5
            trim = -0.1
        elif t_min < 5.3:
            # Tack from 350 to 85 with speed drop
            frac = (t_min - 5.0) / 0.3
            hdg = (350.0 + frac * 95.0) % 360.0
            cog = (hdg - 6.0) % 360.0
            sog = 2.4 + 2.0 * abs(frac - 0.5) * 2.0
            heel = -10.0 + frac * 19.0
            trim = 0.2
        elif t_min < 12.0:
            hdg = 85.0
            cog = 78.0
            sog = 4.8
            heel = 9.0
            trim = 0.1
        else:
            # Downwind/reach leg with -22 deg current drift
            hdg = 165.0
            cog = 143.0
            sog = 6.2
            heel = 3.5
            trim = 0.0
        dist_m = sog * 0.514444 * 0.5
        lat += (dist_m * math.cos(math.radians(cog))) / 111132.0
        lon += (dist_m * math.sin(math.radians(cog))) / (111320.0 * math.cos(math.radians(lat)))
        lines.append(
            f"{ts.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3]}+0000,"
            f"{lat:.7f},{lon:.7f},{sog:.3f},{cog:.1f},{hdg:.1f},{heel:.1f},{trim:.1f}"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _sample_end_of_day_briefing(boat_name: str = "Velvet Hammer") -> RegattaBriefing:
    return RegattaBriefing(
        regatta_id="50577",
        regatta_name="AYC Frostbite Series 1",
        provider="manual",
        event_url="https://www.yachtscoring.com/emenu/50577",
        phase="end_of_day",
        generated_at="2026-12-06T18:00:00-05:00",
        target_date="2026-12-06",
        day_number=4,
        total_race_days=6,
        boat_class_focus="J/105",
        boat_name_focus=boat_name,
        headline="Day 4 Debrief",
        executive_summary="Two light-air races sailed on Dec 6.",
        regatta_summary=RegattaSummary(
            regatta_name="AYC Frostbite Series 1",
            venue=VenueLocation(
                venue_name="Annapolis Yacht Club",
                latitude=38.97396,
                longitude=-76.48529,
                coordinate_source="geocoded",
                timezone="America/New_York",
            ),
        ),
        next_day_logistics=LogisticsChecklist(),
    )


def test_stage2_schema_remains_under_20kb_with_telemetry_commentary() -> None:
    schema_bytes = len(json.dumps(RegattaBriefingSynthesis.model_json_schema()).encode("utf-8"))
    assert schema_bytes < 20_000, f"Stage 2 schema exceeded 20KB guard: {schema_bytes} bytes"


@pytest.mark.skipif(not REAL_DEC6_CSV.is_file(), reason="Dec 6 Vakaros CSV not present in workspace")
def test_real_dec6_vakaros_csv_detects_courses_breaks_and_drift() -> None:
    assert inspect_vakaros_csv_date(REAL_DEC6_CSV, "America/New_York") == "2026-12-06"

    tb, track_bundles, warns = load_race_telemetry_for_briefing(
        REAL_DEC6_REGATTA,
        "end_of_day",
        boat_name="Velvet Hammer",
        target_date="2026-12-06",
        first_warning_time="12:05",
        prior_races_completed=5,
    )
    assert tb is not None
    assert len(tb.races) == 2
    assert tb.total_samples == 31909
    assert tb.sample_rate_hz == 2.0
    assert tb.overall_max_sog_kts >= 8.0
    assert tb.peak_abs_drift_deg is not None and tb.peak_abs_drift_deg >= 20.0
    assert any(b.duration_min >= 50.0 for b in tb.dock_breaks)

    r6, r7 = tb.races
    assert r6.race_label == "Race 6"
    assert r6.course_name == "Course A"
    assert r6.marks_sequence == ["13", "X2", "9"]
    assert r6.tacks_count >= 2
    assert len(r6.legs) == 4
    assert len(r6.chart_points) >= 50

    assert r7.race_label == "Race 7"
    assert r7.course_name == "Course B"
    assert r7.marks_sequence == ["13", "5", "9"]
    assert len(r7.legs) == 4

    # Compact LLM payload must omit chart_points arrays
    llm_payload = build_llm_telemetry_payload(tb)
    assert llm_payload["available"] is True
    assert "chart_points" not in json.dumps(llm_payload)


def test_sidecar_overrides_race_windows_and_target_speed(tmp_path: Path) -> None:
    reg_dir = tmp_path / "50577_test"
    csv_path = reg_dir / "telemetry/velvet_hammer/Atlas_Test.csv"
    start_utc = datetime(2026, 12, 6, 17, 0, 0, tzinfo=timezone.utc)  # 12:00 EST
    _write_synthetic_vakaros_csv(csv_path, start_utc, duration_min=20)

    sidecar_path = csv_path.with_suffix(".meta.json")
    sidecar_path.write_text(
        json.dumps(
            {
                "target_speed_kts": 4.5,
                "races": [
                    {
                        "race_label": "Race 6 (Override)",
                        "course_name": "Custom W/L",
                        "start_time": "12:01:00",
                        "finish_time": "12:18:00",
                        "notes": "Postponed start override",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    assert find_sidecar_for_csv(csv_path) == sidecar_path
    assert load_sidecar_config(sidecar_path)["target_speed_kts"] == 4.5

    tb, _, warns = load_race_telemetry_for_briefing(
        reg_dir,
        "end_of_day",
        boat_name="Velvet Hammer",
        target_date="2026-12-06",
    )
    assert tb is not None
    assert tb.sidecar_used is True
    assert tb.sidecar_file == "Atlas_Test.meta.json"
    assert len(tb.races) == 1
    r = tb.races[0]
    assert r.race_label == "Race 6 (Override)"
    assert r.course_name == "Custom W/L"
    assert r.detection_source == "sidecar"
    assert r.target_speed_kts == 4.5
    assert r.pct_above_target is not None and r.pct_above_target > 50.0
    assert r.tacks_count >= 1
    assert r.notes == "Postponed start override"


def test_strict_per_boat_and_phase_privacy_isolation(tmp_path: Path) -> None:
    reg_dir = tmp_path / "50577_test"
    csv_path = reg_dir / "telemetry/velvet_hammer/Atlas_Dec6.csv"
    _write_synthetic_vakaros_csv(csv_path, datetime(2026, 12, 6, 17, 0, 0, tzinfo=timezone.utc))

    # Sibling boat must NEVER read velvet_hammer's telemetry
    tb_other, _, _ = load_race_telemetry_for_briefing(
        reg_dir, "end_of_day", boat_name="Dragonfly", target_date="2026-12-06"
    )
    assert tb_other is None

    # Boat-agnostic briefing must NEVER read private telemetry
    tb_shared, _, _ = load_race_telemetry_for_briefing(
        reg_dir, "end_of_day", boat_name=None, target_date="2026-12-06"
    )
    assert tb_shared is None

    # pre_day and pre_regatta must NEVER load telemetry
    for phase in ("pre_day", "pre_regatta"):
        tb_pre, _, _ = load_race_telemetry_for_briefing(
            reg_dir, phase, boat_name="Velvet Hammer", target_date="2026-12-06"
        )
        assert tb_pre is None

    # Wrong date must not match
    tb_wrong_date, _, _ = load_race_telemetry_for_briefing(
        reg_dir, "end_of_day", boat_name="Velvet Hammer", target_date="2026-11-29"
    )
    assert tb_wrong_date is None

    # Sidecar naming a different boat must be rejected even if placed inside dragonfly's folder
    misplaced = reg_dir / "telemetry/dragonfly/WrongBoat.csv"
    _write_synthetic_vakaros_csv(misplaced, datetime(2026, 12, 6, 17, 0, 0, tzinfo=timezone.utc))
    misplaced.with_suffix(".meta.json").write_text(
        json.dumps({"boat_name": "Velvet Hammer"}),
        encoding="utf-8",
    )
    tb_mismatch, _, warns = load_race_telemetry_for_briefing(
        reg_dir, "end_of_day", boat_name="Dragonfly", target_date="2026-12-06"
    )
    assert tb_mismatch is None
    assert any("does not match target boat" in w for w in warns)


def test_cli_telemetry_file_requires_single_named_boat(tmp_path: Path) -> None:
    from src.morning_briefing import main as cli_main

    csv_in = tmp_path / "regattas.csv"
    csv_in.write_text(
        "regatta_id,name,url,provider,boat_class,boat_name\n"
        "50577,AYC Frostbite,https://www.yachtscoring.com/emenu/50577,manual,J/105,Velvet Hammer\n"
        "50577,AYC Frostbite,https://www.yachtscoring.com/emenu/50577,manual,J/105,Dragonfly\n",
        encoding="utf-8",
    )
    tel_csv = tmp_path / "Atlas.csv"
    _write_synthetic_vakaros_csv(tel_csv, datetime(2026, 12, 6, 17, 0, 0, tzinfo=timezone.utc))

    # Without --boat-name (would hit multiple boats) -> must reject with exit code 1
    assert cli_main(["--input", str(csv_in), "--phase", "end_of_day", "--telemetry-file", str(tel_csv)]) == 1
    # With --shared-only -> must reject with exit code 1
    assert cli_main(["--input", str(csv_in), "--phase", "end_of_day", "--shared-only", "--telemetry-file", str(tel_csv)]) == 1


def test_track_map_rendering_interactive_html_and_boat_export(tmp_path: Path) -> None:
    regattas_dir = tmp_path / "regattas"
    reg_dir = regattas_dir / "50577_test"
    csv_path = reg_dir / "telemetry/velvet_hammer/Atlas_Dec6.csv"
    _write_synthetic_vakaros_csv(csv_path, datetime(2026, 12, 6, 17, 0, 0, tzinfo=timezone.utc))

    tb, track_bundles, _ = load_race_telemetry_for_briefing(
        reg_dir, "end_of_day", boat_name="Velvet Hammer", target_date="2026-12-06"
    )
    assert tb is not None
    tb.headline_summary = "Telemetry confirmed brisk reach speed and clean upwind tacks."
    tb.execution_highlights = ["Peaked at 6.2 kt on the channel reach."]
    tb.coaching_observations = ["Watch cross-track current drift (-22°)."]

    # Render track PNG (offline fallback basemap since tmp_path has no DEM cache)
    for tr, slices in track_bundles:
        for s_i, e_i, r in slices:
            r.track_map = render_race_track_map(
                tr,
                s_i,
                e_i,
                r,
                regatta_dir=reg_dir,
                boat_name="Velvet Hammer",
                dem_cache_dir=tmp_path / "no_dem_cache",
            )
            png_file = reg_dir / r.track_map.image_path.lstrip("../")
            assert png_file.is_file()
            assert png_file.stat().st_size > 5_000

    # Verify SVG chart data generation
    chart_data = build_race_telemetry_chart_data(tb.races[0])
    assert chart_data is not None
    assert chart_data["sog_line_points"]
    assert chart_data["heel_line_points"]
    assert chart_data["drift_line_points"]
    parsed_pts = json.loads(chart_data["points_json"])
    assert len(parsed_pts) >= 10

    briefing = _sample_end_of_day_briefing("Velvet Hammer")
    briefing.race_telemetry = tb

    briefings_dir = reg_dir / "briefings"
    stem = "day_04_2026-12-06_end_of_day"
    paths = write_briefing_outputs(briefing, briefings_dir, stem=stem, boat_slug="velvet_hammer")

    assert "telemetry_html" in paths
    assert paths["telemetry_html"].name == telemetry_filename(stem)
    assert paths["telemetry_html"].is_file()

    # Verify Page 1 HTML & Markdown include telemetry summary & detail link
    p1_html = paths["html"].read_text(encoding="utf-8")
    assert "On-Water Race Telemetry Summary" in p1_html
    assert telemetry_filename(stem) in p1_html
    assert "Confirmed by Telemetry" in p1_html

    md_text = paths["md"].read_text(encoding="utf-8")
    assert "## On-Water Race Telemetry" in md_text
    assert "Race-by-Race Telemetry Summary" in md_text

    # Verify interactive detail HTML page contains SVG charts, hover tooltip JS, and track PNG
    tel_html = paths["telemetry_html"].read_text(encoding="utf-8")
    assert "tel-tooltip" in tel_html
    assert "data-chart-kind=\"sog\"" in tel_html
    assert "data-chart-kind=\"heel\"" in tel_html
    assert "data-chart-kind=\"drift\"" in tel_html
    assert "handlePointer" in tel_html
    assert ".png" in tel_html

    # Verify boat hub links Telemetry & Tracks
    boat_hub_html = paths["boat_hub"].read_text(encoding="utf-8")
    assert telemetry_filename(stem) in boat_hub_html
    assert "Telemetry & Tracks" in boat_hub_html or "Telemetry &amp; Tracks" in boat_hub_html

    # Verify isolated boat site export copies the track PNG and keeps shared exports clean
    export_root = tmp_path / "dist"
    res = export_boat_bundle(
        regattas_dir,
        export_root,
        "velvet_hammer",
        boat_name_hint="Velvet Hammer",
        boats_dir=tmp_path / "no_boats",
    )
    assert res.missing_assets == []
    exported_tel = export_root / "velvet_hammer" / "50577_test" / "briefings" / telemetry_filename(stem)
    assert exported_tel.is_file()
    exported_pngs = list((export_root / "velvet_hammer" / "50577_test" / "images" / "velvet_hammer").glob("track_*.png"))
    assert len(exported_pngs) == 1
    # Confirm no track PNG leaked into shared images/ root
    assert list((export_root / "velvet_hammer" / "50577_test" / "images").glob("track_*.png")) == []

    # Export sibling boat Dragonfly and confirm ZERO Velvet Hammer telemetry/track files leak
    dragonfly_briefing = _sample_end_of_day_briefing("Dragonfly")
    write_briefing_outputs(dragonfly_briefing, briefings_dir, stem=stem, boat_slug="dragonfly")
    export_boat_bundle(
        regattas_dir,
        export_root,
        "dragonfly",
        boat_name_hint="Dragonfly",
        boats_dir=tmp_path / "no_boats",
    )
    dragonfly_root = export_root / "dragonfly"
    dragonfly_files = [p.relative_to(dragonfly_root).as_posix() for p in dragonfly_root.rglob("*") if p.is_file()]
    assert not any("telemetry" in p or "velvet_hammer" in p or "track_" in p for p in dragonfly_files)

    # Shared briefing collector must ignore any root briefing containing race_telemetry
    leaked_root = briefing.model_copy(update={"boat_name_focus": None})
    (briefings_dir / "leaked_root.json").write_text(leaked_root.model_dump_json(), encoding="utf-8")
    assert collect_shared_briefings(regattas_dir) == []
