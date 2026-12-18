"""Offline unit & integration tests for bathymetry-driven spatial tidal current modeling (Spec 009)."""

from __future__ import annotations

from datetime import datetime, timedelta
import io
import json
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
import numpy as np
from PIL import Image
import pytest

from src.agent.briefing_agent import MorningBriefingAgent, _derive_tidal_window_hhmm
from src.briefing.scheduler import BriefingRequest
from src.export_boat_site import export_boat_bundle
from src.models.briefing import (
    CourseAreaSpec,
    CourseMarkLocation,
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
    format_tidal_bullets,
    render_briefing_html,
    render_briefing_markdown,
    render_tides_currents_html,
    write_briefing_outputs,
)
from src.render.current_map_renderer import render_race_window_current_snapshots
from src.tools.bathymetry import BathymetryGrid, decode_geotiff_elevation, fetch_bathymetry_dem
from src.tools.course_area import (
    compute_area_hash,
    destination_lat_lon,
    parse_si_marks_from_markdown,
    resolve_course_area,
)
from src.tools.current_model import (
    BayCurrentForcingSeries,
    TideForcingSeries,
    depth_turn_lag_minutes,
    evaluate_race_window_currents,
    solve_or_load_hydraulic_basis,
)
from src.tools.noaa_tides import get_tidal_current_brief

TZ_NY = ZoneInfo("America/New_York")
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _make_f32_tiff_bytes(elev: np.ndarray) -> bytes:
    buf = io.BytesIO()
    img = Image.fromarray(elev.astype(np.float32), mode="F")
    img.save(buf, format="TIFF")
    return buf.getvalue()


def _synthetic_estuary_elev(h: int = 48, w: int = 72) -> np.ndarray:
    """Create a synthetic E-W river estuary with land north/south, deep center channel (8m), shallow banks (1.4m),
    narrow upstream cut at west edge, and open bay at east edge."""
    elev = np.full((h, w), 5.0, dtype=np.float32)  # land (+5m)
    cy = h / 2.0
    for r in range(h):
        for c in range(w):
            # Channel widens smoothly from west (half-width 6) to open bay on east (half-width 20)
            frac_x = c / float(w - 1)
            half_w = 6.0 + 14.0 * (frac_x ** 2)
            dist = abs(r - cy)
            if dist <= half_w:
                norm_d = dist / max(1.0, half_w)
                # Parabolic depth profile: 8.0m in center, ~1.2m near shore
                depth = 1.2 + 6.8 * max(0.0, 1.0 - norm_d ** 2)
                elev[r, c] = -depth
    return elev


def _synthetic_tide_series(amplitude_m: float = 0.45, period_min: float = 745.0) -> TideForcingSeries:
    mins = np.arange(-1440.0, 2886.0, 6.0, dtype=np.float64)
    # Low tide around 09:00 (540 min), rising through 12:00 (720 min), High tide around 15:12 (912 min)
    phase = 2.0 * math.pi * (mins - 540.0) / period_min - math.pi / 2.0
    levs = 0.5 + amplitude_m * np.sin(phase)
    ts = TideForcingSeries(minutes=mins, levels_m=levs, max_rate_mps=0.0)
    ts.max_rate_mps = max(abs(ts.rate_at(float(m))) for m in range(0, 1440, 6))
    return ts


def _synthetic_bay_series() -> BayCurrentForcingSeries:
    return BayCurrentForcingSeries(
        event_minutes=[-120.0, 240.0, 560.0, 740.0, 930.0, 1120.0, 1320.0],
        event_signed_kts=[-0.6, 0.0, 0.75, 0.0, -0.7, 0.0, 0.65],
        flood_dir_deg=25.0,
        ebb_dir_deg=205.0,
    )


# ---------------------------------------------------------------------------
# 1. SI Mark Parsing & Course Area Resolution
# ---------------------------------------------------------------------------

def test_recenter_fallback_bbox_shifts_over_water(tmp_path: Path):
    """When a venue_fallback box lands mostly on land, the model shifts toward navigable water."""
    # Mock DEM: land everywhere east of lon -82.55, deep water (4m) everywhere west of lon -82.55
    def _handler(request: httpx.Request) -> httpx.Response:
        qs = dict(request.url.params)
        min_lon, min_lat, max_lon, max_lat = [float(x) for x in qs["bbox"].split(",")]
        cols, rows = [int(x) for x in qs["size"].split(",")]
        lons = np.linspace(min_lon, max_lon, cols, dtype=np.float32)
        elev = np.where(lons[None, :] < -82.55, -4.0, 5.0).astype(np.float32)
        elev = np.broadcast_to(elev, (rows, cols)).copy()
        return httpx.Response(200, content=_make_f32_tiff_bytes(elev), headers={"content-type": "image/tiff"})

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    try:
        # Initial box centered inland (-82.53), only ~16% water on far west edge
        area = CourseAreaSpec(
            area_name="Sarasota Bay",
            min_lon=-82.56,
            max_lon=-82.50,
            min_lat=27.31,
            max_lat=27.36,
            bbox_source="venue_fallback",
        )
        midnight = datetime(2027, 1, 9, 0, 0, tzinfo=TZ_NY)
        res = evaluate_race_window_currents(
            area,
            race_date_midnight=midnight,
            window_start_dt=datetime(2027, 1, 9, 12, 0, tzinfo=TZ_NY),
            window_end_dt=datetime(2027, 1, 9, 16, 0, tzinfo=TZ_NY),
            tide_series=_synthetic_tide_series(),
            bay_series=_synthetic_bay_series(),
            cache_dir=tmp_path / "dem",
            http_client=client,
            target_max_px=60,
        )
        assert res is not None
        # Shifted west so much more of the box is navigable water (< -82.55)
        assert res.summary.bbox[0] < -82.57
        wet_frac = res.basis.wet_cell_count / float(res.basis.grid.depth_m.size)
        assert wet_frac >= 0.55
    finally:
        client.close()


def test_subordinate_tide_station_uses_cosine_hilo_fallback(tmp_path: Path):
    """Subordinate ('S') tide stations skip interval=6 and cosine-interpolate 3-day interval=hilo."""
    seen_intervals: list[str] = []
    elev_bytes = _make_f32_tiff_bytes(_synthetic_estuary_elev(40, 60))

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "stations.json" in url:
            if "type=tidepredictions" in url:
                return httpx.Response(200, json={"stations": [{"id": "8726083", "name": "Sarasota", "state": "FL", "lat": 27.3317, "lng": -82.545, "type": "S"}]})
            if "type=currentpredictions" in url:
                return httpx.Response(200, json={"stations": [{"id": "ACT8386", "name": "Golden Gate Point", "state": "FL", "lat": 27.33, "lng": -82.55, "type": "S", "currbin": 1}]})
            if "type=currents" in url:
                return httpx.Response(200, json={"stations": []})
        if "datagetter" in url:
            iv = request.url.params.get("interval", "")
            if request.url.params.get("product") == "predictions":
                seen_intervals.append(iv)
                assert iv != "6", "Subordinate tide station must not query interval=6"
                return httpx.Response(
                    200,
                    json={
                        "predictions": [
                            {"t": "2027-01-08 22:00", "v": "0.30", "type": "H"},
                            {"t": "2027-01-09 05:00", "v": "-0.05", "type": "L"},
                            {"t": "2027-01-09 12:30", "v": "0.35", "type": "H"},
                            {"t": "2027-01-09 19:00", "v": "0.02", "type": "L"},
                            {"t": "2027-01-10 01:30", "v": "0.32", "type": "H"},
                        ]
                    },
                )
            if request.url.params.get("product") == "currents_predictions":
                return httpx.Response(
                    200,
                    json={
                        "current_predictions": {
                            "cp": [
                                {"Time": "2027-01-09 08:00", "Type": "slack", "Velocity_Major": 0.0, "meanFloodDir": 15.0, "meanEbbDir": 195.0},
                                {"Time": "2027-01-09 11:30", "Type": "flood", "Velocity_Major": 0.5, "meanFloodDir": 15.0, "meanEbbDir": 195.0},
                                {"Time": "2027-01-09 15:00", "Type": "slack", "Velocity_Major": 0.0, "meanFloodDir": 15.0, "meanEbbDir": 195.0},
                                {"Time": "2027-01-09 18:30", "Type": "ebb", "Velocity_Major": -0.5, "meanFloodDir": 15.0, "meanEbbDir": 195.0},
                            ]
                        }
                    },
                )
        if "ImageServer/exportImage" in url:
            return httpx.Response(200, content=elev_bytes, headers={"content-type": "image/tiff"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        out = get_tidal_current_brief(
            27.336,
            -82.55,
            race_date="2027-01-09",
            window_start="12:00",
            window_end="16:00",
            cache_dir=tmp_path / "noaa",
            dem_cache_dir=tmp_path / "dem",
            http_client=client,
            enable_bathymetry_model=True,
            images_dir=tmp_path / "imgs",
        )
    assert out["tactical_weighting"] == "bathymetry_modeled_current"
    assert out["modeled_currents"] is not None
    assert all(s["tide_height_ft"] is not None for s in out["modeled_currents"]["snapshot_images"])
    assert "6" not in seen_intervals


def test_format_tidal_bullets_structured_and_legacy_paragraphs():
    # 1. Structured newline bullets with bold lead-in labels
    structured = (
        "- **12:00–13:30 (Ebb):** Channel ebbs 0.10–0.13 kt SE toward Low Tide at 13:26.\n"
        "- **13:30–14:30 (Turn):** Shallows turn ~36 min before the deep channel.\n"
        "- **14:30–16:00 (Flood):** Builds to 0.14–0.18 kt NW in the main channel."
    )
    out = format_tidal_bullets(structured)
    assert len(out) == 3
    assert out[0] == ("12:00–13:30 (Ebb)", "Channel ebbs 0.10–0.13 kt SE toward Low Tide at 13:26.")
    assert out[1][0] == "13:30–14:30 (Turn)"
    assert out[2][0] == "14:30–16:00 (Flood)"

    # 2. Legacy single-paragraph prose preserves decimals (0.13 kt, 3.20 nm) and splits cleanly on sentences
    legacy = (
        "12:00 EST (Race 1 Start): Ebb falling toward Low Tide (-0.14 ft). "
        "Channel marks ebb at 0.13 kt SE while shallows are slack. "
        "CRITICAL CAVEAT: Speeds are modeled estimates; check drift before start."
    )
    out_legacy = format_tidal_bullets(legacy)
    assert len(out_legacy) == 3
    assert out_legacy[0] == ("12:00 EST (Race 1 Start)", "Ebb falling toward Low Tide (-0.14 ft).")
    assert out_legacy[1] == ("", "Channel marks ebb at 0.13 kt SE while shallows are slack.")
    assert out_legacy[2] == ("CRITICAL CAVEAT", "Speeds are modeled estimates; check drift before start.")


def test_derive_tidal_window_anchors_at_first_warning():
    assert _derive_tidal_window_hhmm("2026-12-13", "12:00 EST") == ("12:00", "16:00")
    assert _derive_tidal_window_hhmm("2026-12-13", "10:30 EST") == ("10:30", "14:30")
    assert _derive_tidal_window_hhmm("2026-12-13", None) == ("09:00", "16:30")


def test_parse_ayc_frostbite_si_attachment_b_marks():
    si_path = (
        PROJECT_ROOT
        / "regattas"
        / "50577_20262027_AYC_Frostbite_Series_1"
        / "md"
        / "SI_Attachment_B_-_Courses_Updated_Nov_13,_2026.md"
    )
    if not si_path.exists():
        pytest.skip("AYC Frostbite SI Attachment B fixture not present.")
    marks = parse_si_marks_from_markdown(si_path.read_text(encoding="utf-8"))
    by_id = {m.mark_id: m for m in marks}

    assert set(by_id.keys()) == {"1", "A", "B", "13", "14", "X1", "7", "9", "5", "X2"}
    assert by_id["1"].designator == "1SC"
    assert by_id["1"].color == "green"
    assert by_id["14"].designator == "14"
    assert by_id["14"].color == "red"
    assert by_id["X1"].is_drop_mark is True
    assert by_id["X1"].offset_nm == pytest.approx(0.1)
    assert by_id["X1"].offset_bearing_deg == pytest.approx(135.0)
    assert by_id["X2"].is_drop_mark is True
    assert by_id["X2"].offset_nm == pytest.approx(0.3)
    assert by_id["X2"].offset_bearing_deg == pytest.approx(270.0)
    assert '"4"' in by_id["X2"].offset_anchor


def test_resolve_course_area_enc_and_relative_offset(tmp_path: Path):
    reg_dir = tmp_path / "50577_AYC_Frostbite"
    md_dir = reg_dir / "md"
    md_dir.mkdir(parents=True)
    (md_dir / "SI_Attachment_B_Courses.md").write_text(
        """---
document_title: "SI Attachment B"
---
| MARK # | DESCRIPTION |
| --- | --- |
| 1 | Green Can "1SC" |
| 13 | Green Can "13" |
| 9 | Annapolis Harbor Channel Lighted Buoy "9" |
| X2 | Inflatable dropmark 0.3 nm West of Fl Red "4" |
""",
        encoding="utf-8",
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "enc_harbour/MapServer?" in url and "/query" not in url:
            return httpx.Response(
                200,
                json={"layers": [{"id": 12, "name": "Buoy_Lateral_point"}]},
            )
        if "/12/query" in url:
            return httpx.Response(
                200,
                json={
                    "features": [
                        {
                            "attributes": {"OBJNAM": "Spa Creek Entrance Can 1SC", "COLOUR": "4", "BOYSHP": "2"},
                            "geometry": {"x": -76.4760, "y": 38.9720},
                        },
                        {
                            "attributes": {"OBJNAM": "Severn River Buoy 13", "COLOUR": "4", "BOYSHP": "2"},
                            "geometry": {"x": -76.4710, "y": 38.9825},
                        },
                        {
                            "attributes": {"OBJNAM": "Annapolis Harbor Channel Lighted Buoy 9", "COLOUR": "4", "BOYSHP": "4"},
                            "geometry": {"x": -76.4620, "y": 38.9690},
                        },
                        {
                            "attributes": {"OBJNAM": "Annapolis Harbor Channel Lighted Buoy 4", "COLOUR": "3", "BOYSHP": "4"},
                            "geometry": {"x": -76.4400, "y": 38.9580},
                        },
                    ]
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    try:
        spec = resolve_course_area(
            38.9740,
            -76.4853,
            regatta_dir=reg_dir,
            area_name="Spa Creek & Severn River",
            enc_cache_dir=tmp_path / "enc_cache",
            http_client=client,
            as_of=datetime(2026, 12, 6, 8, 0, tzinfo=TZ_NY),
        )
    finally:
        client.close()

    assert spec.bbox_source == "si_marks"
    by_id = {m.mark_id: m for m in spec.marks}
    assert {"1", "13", "9", "X2"}.issubset(by_id.keys())
    assert by_id["1"].source == "noaa_enc"
    assert by_id["X2"].source == "relative_offset"
    # X2 should be 0.3 nm West of Buoy 4 (-76.4400, 38.9580)
    exp_lat, exp_lon = destination_lat_lon(38.9580, -76.4400, 0.3, 270.0)
    assert by_id["X2"].latitude == pytest.approx(exp_lat, abs=1e-4)
    assert by_id["X2"].longitude == pytest.approx(exp_lon, abs=1e-4)
    assert (reg_dir / "course_area_resolved.json").exists()


def test_resolve_course_area_config_override_per_class(tmp_path: Path):
    reg_dir = tmp_path / "nood"
    reg_dir.mkdir()
    (reg_dir / "course_area_config.json").write_text(
        json.dumps(
            {
                "area_name": "Chesapeake Default",
                "bbox": [-76.50, 38.94, -76.42, 39.00],
                "upstream_area_km2": 25.0,
                "classes": {
                    "J/105": {
                        "area_name": "Circle Alpha (J/105)",
                        "bbox": [-76.46, 38.92, -76.40, 38.97],
                        "upstream_area_km2": 0.0,
                        "marks": [
                            {"mark_id": "W1", "name": "Windward Mark", "latitude": 38.955, "longitude": -76.43}
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    spec = resolve_course_area(
        38.95,
        -76.43,
        regatta_dir=reg_dir,
        boat_class_focus="J/105",
        document_texts=[],
    )
    assert spec.bbox_source == "config_override"
    assert spec.area_name == "Circle Alpha (J/105)"
    assert spec.upstream_area_km2 == 0.0
    assert spec.min_lon == pytest.approx(-76.46)
    assert len(spec.marks) == 1 and spec.marks[0].mark_id == "W1"


def test_resolve_course_area_venue_fallback_without_marks(tmp_path: Path):
    spec = resolve_course_area(
        27.3364,
        -82.5800,
        regatta_dir=tmp_path,
        area_name="Sarasota Bay",
        document_texts=[("NOR", "NOR", "Racing will take place on Sarasota Bay north of New Pass Channel.")],
    )
    assert spec.bbox_source == "venue_fallback"
    assert spec.marks == []
    assert spec.max_lat > 27.3364 > spec.min_lat
    assert spec.max_lon > -82.5800 > spec.min_lon


# ---------------------------------------------------------------------------
# 2. Bathymetry DEM Decoding, Caching & Stale Fallback
# ---------------------------------------------------------------------------

def test_fetch_bathymetry_dem_decode_cache_and_stale_fallback(tmp_path: Path):
    elev = _synthetic_estuary_elev(40, 60)
    elev[0, 0] = -9999.0  # NoData sentinel
    tiff_bytes = _make_f32_tiff_bytes(elev)
    calls = {"count": 0, "fail": False}

    def _handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["fail"]:
            return httpx.Response(500, text="server error")
        return httpx.Response(200, content=tiff_bytes, headers={"content-type": "image/tiff"})

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    t0 = datetime(2026, 12, 1, 9, 0, tzinfo=TZ_NY)
    try:
        grid1 = fetch_bathymetry_dem(
            -76.50, 38.95, -76.43, 39.00,
            target_max_px=60,
            cache_dir=tmp_path / "dem",
            http_client=client,
            as_of=t0,
        )
        assert grid1 is not None
        assert calls["count"] == 1
        assert np.isnan(grid1.elev_m[0, 0])
        assert grid1.depth_m[20, 30] == pytest.approx(8.0, abs=0.2)

        # Second call within 30-day TTL -> 0 HTTP requests
        grid2 = fetch_bathymetry_dem(
            -76.50, 38.95, -76.43, 39.00,
            target_max_px=60,
            cache_dir=tmp_path / "dem",
            http_client=client,
            as_of=t0 + timedelta(days=5),
        )
        assert grid2 is not None
        assert calls["count"] == 1

        # Expired cache + server error -> stale fallback with warning
        calls["fail"] = True
        warns: list[str] = []
        grid3 = fetch_bathymetry_dem(
            -76.50, 38.95, -76.43, 39.00,
            target_max_px=60,
            cache_dir=tmp_path / "dem",
            http_client=client,
            as_of=t0 + timedelta(days=45),
            warnings=warns,
        )
        assert grid3 is not None
        assert any("stale local cache" in w.lower() for w in warns)
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 3. 2D h^(5/3) Sparse Solver Physics & Static PNG Renderer
# ---------------------------------------------------------------------------

def test_hydraulic_solver_physics_mass_conservation_relief_and_lag(tmp_path: Path):
    elev = _synthetic_estuary_elev(48, 72)
    depth = np.where(elev < 0, -elev, 0.0).astype(np.float32)
    grid = BathymetryGrid(
        depth_m=depth,
        elev_m=elev,
        min_lon=-76.50,
        min_lat=38.95,
        max_lon=-76.44,
        max_lat=38.99,
        dx_m=72.0,
        dy_m=92.0,
        dem_source="Synthetic Estuary DEM",
        cache_key="synth_estuary",
    )
    area = CourseAreaSpec(
        area_name="Synthetic Severn Estuary",
        min_lon=-76.50,
        min_lat=38.95,
        max_lon=-76.44,
        max_lat=38.99,
        upstream_area_km2=20.0,
        deep_channel_lag_min=60.0,
        marks=[
            CourseMarkLocation(mark_id="13", name="Channel Mark 13", latitude=38.970, longitude=-76.475, source="noaa_enc"),
            CourseMarkLocation(mark_id="SH", name="North Shoal", latitude=38.974, longitude=-76.475, source="noaa_enc"),
        ],
    )

    basis = solve_or_load_hydraulic_basis(
        grid,
        area,
        bay_station_lat_lon=(38.97, -76.42),
        cache_dir=tmp_path / "dem_cache",
    )
    assert basis.regime == "estuary_river"
    assert basis.upstream_area_km2 == 20.0
    assert np.any(basis.open_bay_mask[:, -1])
    assert np.any(basis.upstream_cut_mask[:, 0])

    # Mass conservation check on upstream basis across mid-channel column c = 25:
    # Total westward flux (-vx * h * dy) per 1 km^2 unit forcing should be ~1e6 m^3/s
    col = 25
    wet_col = basis.wet_mask[:, col]
    flux_west = float(np.sum((-basis.up_vx[wet_col, col]) * grid.depth_m[wet_col, col] * grid.dy_m))
    assert flux_west == pytest.approx(1.0e6, rel=0.12)

    # Evaluate across a rising-tide race window (11:30 - 15:30)
    midnight = datetime(2026, 12, 6, 0, 0, tzinfo=TZ_NY)
    win_start = datetime(2026, 12, 6, 11, 30, tzinfo=TZ_NY)
    win_end = datetime(2026, 12, 6, 15, 30, tzinfo=TZ_NY)

    eval_res = evaluate_race_window_currents(
        area,
        race_date_midnight=midnight,
        window_start_dt=win_start,
        window_end_dt=win_end,
        tide_series=_synthetic_tide_series(),
        bay_series=_synthetic_bay_series(),
        tide_station_id="8575512",
        bay_station_id="ACT6106",
        bay_station_lat_lon=(38.97, -76.42),
        cache_dir=tmp_path / "dem_cache",
        preloaded_grid=grid,
    )
    assert eval_res is not None
    summary = eval_res.summary

    # Deep channel faster than shallow flanks, and deeper water lags behind shallows
    assert summary.deep_channel_mean_kts > summary.shallow_mean_kts
    assert summary.shoreline_relief_pct > 20.0
    assert summary.turn_lag_spread_min >= 15.0
    assert depth_turn_lag_minutes(8.0, 60.0) > depth_turn_lag_minutes(1.2, 60.0)
    assert len(eval_res.snapshots) == 5
    assert [s.slot for s in eval_res.snapshots] == ["1130", "1230", "1330", "1430", "1530"]
    assert len(summary.spot_currents) >= 2

    # Render hourly static PNG snapshots and verify valid PNG output
    img_dir = tmp_path / "images"
    refs = render_race_window_current_snapshots(eval_res, area, "2026-12-06", img_dir)
    assert len(refs) == 5
    area_hash = compute_area_hash(area)
    for ref in refs:
        assert ref.title.startswith("2026-12-06 — ")
        assert area_hash in ref.image_path
        png_path = img_dir / Path(ref.image_path).name
        assert png_path.exists()
        with Image.open(png_path) as im:
            assert im.format == "PNG"
            assert im.width == 840
            assert im.height >= 534


# ---------------------------------------------------------------------------
# 4. Boat-Specific Gating, HTML Separation & Boat Site Export
# ---------------------------------------------------------------------------

class _StubProvider(RegattaProvider):
    provider_name = "stub"

    def event_url(self, regatta: RegattaInput) -> str:
        return f"https://example.test/{regatta.regatta_id}"

    def fetch_event_overview(self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False) -> EventPageMetadata:
        return EventPageMetadata(
            regatta_id=regatta.regatta_id,
            regatta_name=regatta.name,
            event_url=self.event_url(regatta),
            venue_text="Annapolis Yacht Club, Annapolis, MD",
        )

    def ensure_documents(self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False) -> RegattaExtractionResult:
        md_dir = regatta_dir / "md"
        md_dir.mkdir(parents=True, exist_ok=True)
        md_file = md_dir / "Sailing_Instructions.md"
        md_file.write_text("# Sailing Instructions\nRace day 1: 2026-12-06, warning 12:00.\n", encoding="utf-8")
        return RegattaExtractionResult(
            regatta=regatta,
            documents=[
                EventDocument(
                    title="Sailing Instructions",
                    safe_stem="Sailing_Instructions",
                    category="SI",
                    source_url="https://example.test/si.pdf",
                    md_path=md_file,
                )
            ],
        )

    def ensure_results(self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False) -> ResultsExtractionResult:
        return ResultsExtractionResult(regatta_id=regatta.regatta_id, regatta_name=regatta.name, available=False)


class _MockGeminiClient:
    """Deterministic two-stage Gemini client recording Stage 2 prompts."""

    def __init__(self) -> None:
        self.calls = 0
        self.stage2_prompts: list[str] = []
        self.models = SimpleNamespace(generate_content=self._generate_content)

    def _generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
        self.calls += 1
        if self.calls == 1:
            fc = SimpleNamespace(
                name="get_tidal_current_brief",
                args={
                    "lat": 38.974,
                    "lon": -76.4853,
                    "race_date": "2026-12-06",
                    "window_start": "11:30",
                    "window_end": "15:30",
                },
            )
            return SimpleNamespace(
                function_calls=[fc],
                candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
                text="",
            )
        if self.calls == 2:
            return SimpleNamespace(function_calls=[], candidates=[], text="Research complete.")

        # Stage 2 structured synthesis
        self.stage2_prompts.append(str(config.system_instruction) + "\n" + str(contents))
        synth = RegattaBriefingSynthesis(
            regatta_id="50577",
            regatta_name="AYC Frostbite",
            event_url="https://example.test/50577",
            phase="pre_day",
            generated_at="2026-12-06T07:00:00-05:00",
            target_date="2026-12-06",
            day_number=1,
            headline="AYC Frostbite Day 4 Briefing",
            executive_summary="Two races scheduled on the Severn River.",
            regatta_summary=RegattaSummary(
                regatta_name="AYC Frostbite",
                start_date="2026-12-06",
                end_date="2026-12-06",
                race_days=[RaceDaySchedule(day_number=1, date="2026-12-06", first_warning_time="12:00 EST")],
                venue=VenueLocation(
                    venue_name="Annapolis Yacht Club",
                    racing_area="Lower Severn River",
                    latitude=38.974,
                    longitude=-76.4853,
                    coordinate_source="geocoded",
                ),
            ),
            tidal_tactical_analysis=TacticalTideCurrentAnalysis(
                race_window_timeline="Flood building through start (modeled estimate); shallows turn ~30 min earlier.",
                starting_strategy_and_line_bias="Check actual drift on RC anchor line before start.",
                upwind_downwind_relief_strategy="Work shallow shoreline relief against ebb; channel conveyor on favorable legs.",
                observed_vs_predicted_anomaly="Live PORTS unavailable for future date.",
            ),
            next_day_logistics=LogisticsChecklist(),
            action_items=["Confirm current set on the water before warning."],
        )
        return SimpleNamespace(text=synth.model_dump_json())


def _mock_noaa_and_dem_transport(elev_bytes: bytes) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "stations.json" in url:
            if "type=tidepredictions" in url:
                return httpx.Response(200, json={"stations": [{"id": "8575512", "name": "Annapolis", "state": "MD", "lat": 38.9833, "lng": -76.4816, "type": "R"}]})
            if "type=currentpredictions" in url:
                return httpx.Response(200, json={"stations": [{"id": "ACT6106", "name": "Greenbury Point", "state": "MD", "lat": 38.9733, "lng": -76.4167, "type": "S", "currbin": 1}]})
            if "type=currents" in url:
                return httpx.Response(200, json={"stations": []})
        if "datagetter" in url:
            if "product=predictions" in url and "interval=hilo" in url:
                return httpx.Response(
                    200,
                    json={
                        "predictions": [
                            {"t": "2026-12-06 09:00", "v": "0.10", "type": "L"},
                            {"t": "2026-12-06 15:12", "v": "1.55", "type": "H"},
                        ]
                    },
                )
            if "product=predictions" in url and "interval=6" in url:
                preds = []
                base = datetime(2026, 12, 5, 0, 0)
                for step in range(0, 3 * 24 * 10):
                    dt = base + timedelta(minutes=6 * step)
                    m_rel = (dt - datetime(2026, 12, 6, 0, 0)).total_seconds() / 60.0
                    val = 0.5 + 0.45 * math.sin(2.0 * math.pi * (m_rel - 540.0) / 745.0 - math.pi / 2.0)
                    preds.append({"t": dt.strftime("%Y-%m-%d %H:%M"), "v": f"{val:.3f}"})
                return httpx.Response(200, json={"predictions": preds})
            if "product=currents_predictions" in url:
                return httpx.Response(
                    200,
                    json={
                        "current_predictions": {
                            "cp": [
                                {"Time": "2026-12-05 22:00", "Type": "ebb", "Velocity_Major": -0.6, "meanFloodDir": 25.0, "meanEbbDir": 205.0},
                                {"Time": "2026-12-06 04:00", "Type": "slack", "Velocity_Major": 0.0, "meanFloodDir": 25.0, "meanEbbDir": 205.0},
                                {"Time": "2026-12-06 09:20", "Type": "flood", "Velocity_Major": 0.75, "meanFloodDir": 25.0, "meanEbbDir": 205.0},
                                {"Time": "2026-12-06 12:20", "Type": "slack", "Velocity_Major": 0.0, "meanFloodDir": 25.0, "meanEbbDir": 205.0},
                                {"Time": "2026-12-06 15:30", "Type": "ebb", "Velocity_Major": -0.7, "meanFloodDir": 25.0, "meanEbbDir": 205.0},
                                {"Time": "2026-12-06 18:40", "Type": "slack", "Velocity_Major": 0.0, "meanFloodDir": 25.0, "meanEbbDir": 205.0},
                            ]
                        }
                    },
                )
        if "ImageServer/exportImage" in url:
            return httpx.Response(200, content=elev_bytes, headers={"content-type": "image/tiff"})
        return httpx.Response(404, json={"error": "unhandled"})

    return httpx.MockTransport(_handler)


def test_boat_briefing_enables_bathymetry_model_and_generic_falls_back(tmp_path: Path):
    elev_bytes = _make_f32_tiff_bytes(_synthetic_estuary_elev(44, 66))
    transport = _mock_noaa_and_dem_transport(elev_bytes)

    def _custom_fetcher(lat, lon, race_date, win_start, win_end, **kwargs):
        with httpx.Client(transport=transport) as c:
            return get_tidal_current_brief(
                lat,
                lon,
                race_date,
                win_start,
                win_end,
                cache_dir=tmp_path / "noaa_cache",
                dem_cache_dir=tmp_path / "dem_cache",
                http_client=c,
                **kwargs,
            )

    provider = _StubProvider()

    # A) Boat-specific briefing -> bathymetry model RUNS
    boat_regatta = RegattaInput(
        regatta_id="50577",
        name="AYC Frostbite",
        provider="manual",
        boat_class="J/105",
        boat_name="Dragonfly",
    )
    reg_dir = tmp_path / "regattas" / boat_regatta.slug
    reg_dir.mkdir(parents=True)
    (reg_dir / "course_area_config.json").write_text(
        json.dumps(
            {
                "area_name": "Lower Severn River",
                "bbox": [-76.50, 38.95, -76.44, 38.99],
                "upstream_area_km2": 22.0,
                "marks": [
                    {"mark_id": "13", "name": "Mark 13", "latitude": 38.970, "longitude": -76.475},
                    {"mark_id": "7", "name": "Mark 7", "latitude": 38.968, "longitude": -76.458},
                ],
            }
        ),
        encoding="utf-8",
    )

    mock_client_boat = _MockGeminiClient()
    agent_boat = MorningBriefingAgent(client=mock_client_boat, tide_fetcher=_custom_fetcher)
    req = BriefingRequest(phase="pre_day", day_number=1, target_date="2026-12-06")
    boat_briefing = agent_boat.generate_briefing(
        boat_regatta,
        provider,
        reg_dir,
        request=req,
        as_of=datetime(2026, 12, 6, 7, 0, tzinfo=TZ_NY),
    )

    tb_boat = boat_briefing.tidal_current_briefing
    assert tb_boat is not None
    assert tb_boat.tactical_weighting == "bathymetry_modeled_current"
    assert tb_boat.modeled_currents is not None
    assert len(tb_boat.modeled_currents.snapshot_images) == 5
    assert len(tb_boat.modeled_currents.spot_currents) >= 2
    assert "BATHYMETRY-MODELED CURRENT MODE" in mock_client_boat.stage2_prompts[0]

    # Render outputs & verify Page 1 has NO current map images while Tides & Currents page HAS all hourly charts in 2-col grid
    outputs = write_briefing_outputs(boat_briefing, reg_dir / "briefings", stem="day_01_2026-12-06_pre_day", boat_slug="dragonfly")

    main_html = outputs["html"].read_text(encoding="utf-8")
    detail_html = outputs["tides_currents_html"].read_text(encoding="utf-8")
    md_text = outputs["md"].read_text(encoding="utf-8")

    assert "Bathymetry-Modeled Currents (Estimate)" in main_html
    assert 'class="tidal-brief-grid"' in main_html
    assert 'class="tidal-bullets"' in main_html
    assert "currents_2026-12-06_" not in main_html  # Page 1 must NOT embed current map PNGs!
    assert "Open Tides &amp; Currents Details" in main_html

    assert "Hourly Modeled Current Maps" in detail_html
    assert 'class="current-maps-grid"' in detail_html
    assert "2026-12-06 — 11:30 EST" in detail_html
    assert "Modeled Currents at Course Marks &amp; Zones (Estimate)" in detail_html
    assert "../../images/currents_2026-12-06_" in detail_html  # Proper boat-subfolder relative path
    assert "Modeled Current Map Snapshots" in md_text

    # Verify export_boat_bundle copies all 5 hourly snapshot PNGs into isolated bundle
    export_res = export_boat_bundle(
        tmp_path / "regattas",
        tmp_path / "dist",
        "dragonfly",
        boat_name_hint="Dragonfly",
    )
    assert export_res.missing_assets == []
    exported_imgs = list((tmp_path / "dist" / "dragonfly" / boat_regatta.slug / "images").glob("currents_2026-12-06_*.png"))
    assert len(exported_imgs) == 5

    # B) Generic briefing (no boat_name) -> MUST fall back to existing NOAA station-only model!
    generic_regatta = RegattaInput(
        regatta_id="50577",
        name="AYC Frostbite",
        provider="manual",
        boat_class=None,
        boat_name=None,
    )
    mock_client_generic = _MockGeminiClient()
    agent_generic = MorningBriefingAgent(client=mock_client_generic, tide_fetcher=_custom_fetcher)
    with patch("src.agent.briefing_agent.resolve_course_area") as spy_resolve:
        generic_briefing = agent_generic.generate_briefing(
            generic_regatta,
            provider,
            reg_dir,
            request=req,
            as_of=datetime(2026, 12, 6, 7, 0, tzinfo=TZ_NY),
        )
        spy_resolve.assert_not_called()

    tb_gen = generic_briefing.tidal_current_briefing
    assert tb_gen is not None
    assert tb_gen.tactical_weighting == "tide_primary_current_summary"
    assert tb_gen.modeled_currents is None
    assert "TIDE-PRIMARY MODE" in mock_client_generic.stage2_prompts[0]
