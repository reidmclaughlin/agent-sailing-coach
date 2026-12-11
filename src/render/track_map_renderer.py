"""Pure-Python Pillow + NumPy static PNG renderer for Vakaros GPS race track maps."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from src.models.briefing import (
    CourseAreaSpec,
    CourseMarkLocation,
    TelemetryRaceSummary,
    TelemetryTrackMapRef,
)
from src.render.current_map_renderer import (
    _DEPTH_PALETTE,
    _LAND_RGB,
    _SHORE_RGB,
    _draw_text_halo,
    _load_font,
)
from src.tools.bathymetry import DEFAULT_DEM_CACHE_DIR
from src.tools.boats import boat_folder_slug
from src.tools.telemetry import ParsedTelemetryTrack

# SOG color ramp stops (fraction of [sog_min, sog_max] -> RGB: navy -> teal -> emerald -> amber -> crimson)
_SOG_STOPS = (
    (0.00, (37, 99, 235)),   # slow: blue
    (0.30, (14, 165, 233)),  # light: cyan
    (0.55, (16, 185, 129)),  # solid: emerald
    (0.80, (245, 158, 11)),  # fast: amber
    (1.00, (220, 38, 38)),   # peak: crimson
)


def _sog_color(sog: float, lo: float, hi: float) -> tuple[int, int, int]:
    span = max(0.5, hi - lo)
    f = max(0.0, min(1.0, (float(sog) - lo) / span))
    for i in range(len(_SOG_STOPS) - 1):
        a, ca = _SOG_STOPS[i]
        b, cb = _SOG_STOPS[i + 1]
        if a <= f <= b:
            t = (f - a) / max(1e-9, b - a)
            return (
                int(round(ca[0] + (cb[0] - ca[0]) * t)),
                int(round(ca[1] + (cb[1] - ca[1]) * t)),
                int(round(ca[2] + (cb[2] - ca[2]) * t)),
            )
    return _SOG_STOPS[-1][1]


def _load_covering_cached_dem(
    min_lon: float,
    min_lat: float,
    max_lon: float,
    max_lat: float,
    cache_dir: Path = DEFAULT_DEM_CACHE_DIR,
) -> tuple[np.ndarray, np.ndarray] | None:
    """Load and crop a cached NOAA DEM raster that covers the requested bbox (offline-only)."""
    if not cache_dir.is_dir():
        return None
    best_crop: tuple[np.ndarray, np.ndarray] | None = None
    best_area = 1e9
    for meta_path in sorted(cache_dir.glob("*.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            d_min_lon = float(meta["min_lon"])
            d_min_lat = float(meta["min_lat"])
            d_max_lon = float(meta["max_lon"])
            d_max_lat = float(meta["max_lat"])
        except Exception:
            continue
        if not (
            d_min_lon <= min_lon
            and d_max_lon >= max_lon
            and d_min_lat <= min_lat
            and d_max_lat >= max_lat
        ):
            continue
        npz_path = meta_path.with_suffix(".npz")
        if not npz_path.is_file():
            continue
        area = (d_max_lon - d_min_lon) * (d_max_lat - d_min_lat)
        if area >= best_area:
            continue
        try:
            with np.load(npz_path) as data:
                depth_m = data["depth_m"].astype(np.float32)
            h, w = depth_m.shape
            c0 = max(0, min(w - 2, int(math.floor((min_lon - d_min_lon) / max(1e-9, d_max_lon - d_min_lon) * w))))
            c1 = max(c0 + 2, min(w, int(math.ceil((max_lon - d_min_lon) / max(1e-9, d_max_lon - d_min_lon) * w))))
            r0 = max(0, min(h - 2, int(math.floor((d_max_lat - max_lat) / max(1e-9, d_max_lat - d_min_lat) * h))))
            r1 = max(r0 + 2, min(h, int(math.ceil((d_max_lat - min_lat) / max(1e-9, d_max_lat - d_min_lat) * h))))
            crop_depth = depth_m[r0:r1, c0:c1]
            wet_mask = crop_depth > 0.05
            if int(np.count_nonzero(wet_mask)) >= 20:
                best_crop = (crop_depth, wet_mask)
                best_area = area
        except Exception:
            continue
    return best_crop


def _render_basemap(
    min_lon: float,
    min_lat: float,
    max_lon: float,
    max_lat: float,
    map_w: int,
    map_h: int,
    cache_dir: Path = DEFAULT_DEM_CACHE_DIR,
) -> tuple[Image.Image, bool]:
    """Render either a cropped cached NOAA bathymetry basemap or a clean nautical chart grid."""
    crop = _load_covering_cached_dem(min_lon, min_lat, max_lon, max_lat, cache_dir=cache_dir)
    if crop is not None:
        depth_m, wet_mask = crop
        h, w = depth_m.shape
        rgb = np.empty((h, w, 3), dtype=np.uint8)
        rgb[:, :] = _LAND_RGB
        bins = np.clip((depth_m / 13.0 * (len(_DEPTH_PALETTE) - 1)).astype(np.int32), 0, len(_DEPTH_PALETTE) - 1)
        rgb[wet_mask] = _DEPTH_PALETTE[bins[wet_mask]]
        # Draw shoreline outline
        land = ~wet_mask
        shore = np.zeros_like(wet_mask)
        if h > 2 and w > 2:
            shore[1:-1, 1:-1] = wet_mask[1:-1, 1:-1] & (
                land[:-2, 1:-1] | land[2:, 1:-1] | land[1:-1, :-2] | land[1:-1, 2:]
            )
        rgb[shore] = _SHORE_RGB
        img = Image.fromarray(rgb, mode="RGB").resize((map_w, map_h), resample=Image.Resampling.BILINEAR)
        return img, True

    # Offline fallback nautical grid
    img = Image.new("RGB", (map_w, map_h), (230, 242, 250))
    draw = ImageDraw.Draw(img)
    for frac in (0.2, 0.4, 0.6, 0.8):
        x = int(round(map_w * frac))
        y = int(round(map_h * frac))
        draw.line([(x, 0), (x, map_h)], fill=(203, 224, 240), width=1)
        draw.line([(0, y), (map_w, y)], fill=(203, 224, 240), width=1)
    return img, False


def _draw_direction_chevron(
    draw: ImageDraw.ImageDraw,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    color: tuple[int, int, int],
) -> None:
    dx, dy = x2 - x1, y2 - y1
    mag = math.hypot(dx, dy)
    if mag < 1.0:
        return
    ux, uy = dx / mag, dy / mag
    mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
    tip = (mx + ux * 6.5, my + uy * 6.5)
    left = (mx - ux * 4.5 - uy * 4.2, my - uy * 4.5 + ux * 4.2)
    right = (mx - ux * 4.5 + uy * 4.2, my - uy * 4.5 - ux * 4.2)
    draw.polygon([tip, left, right], fill=(255, 255, 255))
    tip_i = (mx + ux * 5.0, my + uy * 5.0)
    left_i = (mx - ux * 3.5 - uy * 3.0, my - uy * 3.5 + ux * 3.0)
    right_i = (mx - ux * 3.5 + uy * 3.0, my - uy * 3.5 - ux * 3.0)
    draw.polygon([tip_i, left_i, right_i], fill=color)


def _load_marks_for_regatta(regatta_dir: Path) -> list[CourseMarkLocation]:
    resolved = regatta_dir / "course_area_resolved.json"
    if not resolved.is_file():
        return []
    try:
        spec = CourseAreaSpec.model_validate_json(resolved.read_text(encoding="utf-8"))
        return list(spec.marks)
    except Exception:
        return []


def render_race_track_map(
    track: ParsedTelemetryTrack,
    start_idx: int,
    end_idx: int,
    race: TelemetryRaceSummary,
    *,
    regatta_dir: Path,
    boat_name: str,
    dem_cache_dir: Path = DEFAULT_DEM_CACHE_DIR,
    map_width: int = 920,
    map_height: int = 560,
) -> TelemetryTrackMapRef:
    """Render a standalone PNG GPS track map colored by SOG with marks and roundings."""
    lats = track.lat[start_idx : end_idx + 1]
    lons = track.lon[start_idx : end_idx + 1]
    sogs = track.sog_kts[start_idx : end_idx + 1]
    epochs = track.epoch_sec[start_idx : end_idx + 1]

    min_lat_raw = float(np.min(lats))
    max_lat_raw = float(np.max(lats))
    min_lon_raw = float(np.min(lons))
    max_lon_raw = float(np.max(lons))

    # Pad bounding box ~16% while matching map aspect ratio in meters
    mid_lat = 0.5 * (min_lat_raw + max_lat_raw)
    cos_lat = max(0.25, math.cos(math.radians(mid_lat)))
    span_lat = max(0.004, max_lat_raw - min_lat_raw) * 1.32
    span_lon = max(0.005, max_lon_raw - min_lon_raw) * 1.32

    target_aspect = map_width / float(map_height)
    cur_width_m = span_lon * 111320.0 * cos_lat
    cur_height_m = span_lat * 111132.0
    if cur_width_m / max(1.0, cur_height_m) < target_aspect:
        new_w_m = cur_height_m * target_aspect
        span_lon = new_w_m / (111320.0 * cos_lat)
    else:
        new_h_m = cur_width_m / target_aspect
        span_lat = new_h_m / 111132.0

    c_lat = 0.5 * (min_lat_raw + max_lat_raw)
    c_lon = 0.5 * (min_lon_raw + max_lon_raw)
    min_lat = c_lat - 0.5 * span_lat
    max_lat = c_lat + 0.5 * span_lat
    min_lon = c_lon - 0.5 * span_lon
    max_lon = c_lon + 0.5 * span_lon

    header_h = 56
    footer_h = 42
    total_h = header_h + map_h + footer_h if False else header_h + map_height + footer_h
    canvas = Image.new("RGB", (map_width, total_h), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)

    basemap, has_dem = _render_basemap(
        min_lon, min_lat, max_lon, max_lat, map_width, map_height, cache_dir=dem_cache_dir
    )
    canvas.paste(basemap, (0, header_h))

    def to_xy(lat_v: float, lon_v: float) -> tuple[float, float]:
        x = (lon_v - min_lon) / max(1e-9, max_lon - min_lon) * map_width
        y = header_h + (max_lat - lat_v) / max(1e-9, max_lat - min_lat) * map_height
        return x, y

    # Header bar
    draw.rectangle([(0, 0), (map_width, header_h)], fill=(11, 31, 58))
    font_title = _load_font(17, bold=True)
    font_sub = _load_font(12, bold=False)
    font_lbl = _load_font(12, bold=True)
    font_small = _load_font(11, bold=False)

    course_part = f" — {race.course_name}" if race.course_name else ""
    title_text = f"{race.race_label}{course_part} · {boat_name} ({track.race_date})"
    sub_text = (
        f"{race.start_local_label} – {race.finish_local_label}  |  "
        f"{race.distance_sailed_nm:.2f} nm  |  "
        f"Avg {race.avg_sog_kts:.2f} kt · Peak {race.max_sog_kts:.1f} kt"
    )
    draw.text((16, 10), title_text, font=font_title, fill=(255, 255, 255))
    draw.text((16, 33), sub_text, font=font_sub, fill=(186, 230, 253))

    # Plot resolved course marks within bbox
    marks = _load_marks_for_regatta(regatta_dir)
    rounded_ids = {r.mark_id.upper() for r in race.mark_roundings}
    for m in marks:
        if not (min_lat <= m.latitude <= max_lat and min_lon <= m.longitude <= max_lon):
            continue
        mx, my = to_xy(m.latitude, m.longitude)
        is_rounded = m.mark_id.upper() in rounded_ids
        r_sz = 6.5 if is_rounded else 4.5
        fill_col = (245, 158, 11) if is_rounded else (100, 116, 139)
        pts = [(mx, my - r_sz - 1.5), (mx + r_sz + 1.5, my), (mx, my + r_sz + 1.5), (mx - r_sz - 1.5, my)]
        draw.polygon(pts, fill=(255, 255, 255))
        pts_in = [(mx, my - r_sz), (mx + r_sz, my), (mx, my + r_sz), (mx - r_sz, my)]
        draw.polygon(pts_in, fill=fill_col, outline=(15, 23, 42))
        _draw_text_halo(
            draw,
            (mx + 9, my - 7),
            f"M{m.mark_id}" if m.mark_id.isdigit() else m.mark_id,
            font=font_lbl if is_rounded else font_small,
            fill=(15, 23, 42) if is_rounded else (71, 85, 105),
        )

    # Plot GPS track colored by SOG (downsample gently if > 600 points for crisp rendering)
    sog_lo = max(1.0, float(np.percentile(sogs, 5)))
    sog_hi = max(sog_lo + 1.5, float(np.percentile(sogs, 98)))
    stride = max(1, int(math.ceil(lats.size / 650)))
    xs = []
    ys = []
    cs = []
    for k in range(0, lats.size, stride):
        px, py = to_xy(float(lats[k]), float(lons[k]))
        xs.append(px)
        ys.append(py)
        cs.append(_sog_color(float(sogs[k]), sog_lo, sog_hi))
    if (lats.size - 1) % stride != 0:
        px, py = to_xy(float(lats[-1]), float(lons[-1]))
        xs.append(px)
        ys.append(py)
        cs.append(_sog_color(float(sogs[-1]), sog_lo, sog_hi))

    # White casing pass for contrast over bathymetry
    if len(xs) >= 2:
        casing_pts = list(zip(xs, ys))
        draw.line(casing_pts, fill=(255, 255, 255), width=6, joint="curve")
        for k in range(len(xs) - 1):
            draw.line([(xs[k], ys[k]), (xs[k + 1], ys[k + 1])], fill=cs[k], width=3)

        # Directional chevrons every ~45 segments
        arrow_step = max(18, len(xs) // 14)
        for k in range(arrow_step, len(xs) - 5, arrow_step):
            _draw_direction_chevron(draw, xs[k - 1], ys[k - 1], xs[k + 1], ys[k + 1], cs[k])

    # Mark tack/gybe locations subtly along the track
    s_ep = float(epochs[0])
    for man in race.maneuvers:
        if man.maneuver_type not in ("tack", "gybe"):
            continue
        m_ep = s_ep + man.elapsed_sec
        m_i = max(0, min(lats.size - 1, int(np.searchsorted(epochs, m_ep))))
        tx, ty = to_xy(float(lats[m_i]), float(lons[m_i]))
        col = (124, 58, 237) if man.maneuver_type == "tack" else (14, 116, 144)
        draw.ellipse((tx - 4.5, ty - 4.5, tx + 4.5, ty + 4.5), fill=(255, 255, 255))
        draw.ellipse((tx - 3.0, ty - 3.0, tx + 3.0, ty + 3.0), fill=col)

    # Start & Finish pins
    sx, sy = to_xy(float(lats[0]), float(lons[0]))
    fx, fy = to_xy(float(lats[-1]), float(lons[-1]))
    draw.ellipse((sx - 8, sy - 8, sx + 8, sy + 8), fill=(255, 255, 255))
    draw.ellipse((sx - 6, sy - 6, sx + 6, sy + 6), fill=(22, 163, 74))
    _draw_text_halo(draw, (sx + 10, sy - 8), f"START {race.start_local_label[:5]}", font=font_lbl, fill=(21, 128, 61))

    draw.ellipse((fx - 8, fy - 8, fx + 8, fy + 8), fill=(255, 255, 255))
    draw.ellipse((fx - 6, fy - 6, fx + 6, fy + 6), fill=(220, 38, 38))
    _draw_text_halo(draw, (fx + 10, fy + 4), f"FINISH {race.finish_local_label[:5]}", font=font_lbl, fill=(185, 28, 28))

    # Scale bar (bottom-left of map)
    width_nm = (max_lon - min_lon) * 111320.0 * cos_lat / 1852.0
    bar_nm = 0.25 if width_nm >= 1.2 else (0.1 if width_nm >= 0.4 else 0.05)
    bar_px = int(round((bar_nm / max(1e-6, width_nm)) * map_width))
    bx0, by0 = 20, header_h + map_height - 24
    draw.rectangle([(bx0 - 6, by0 - 16), (bx0 + bar_px + 48, by0 + 10)], fill=(255, 255, 255))
    draw.line([(bx0, by0), (bx0 + bar_px, by0)], fill=(15, 23, 42), width=3)
    draw.line([(bx0, by0 - 4), (bx0, by0 + 4)], fill=(15, 23, 42), width=2)
    draw.line([(bx0 + bar_px, by0 - 4), (bx0 + bar_px, by0 + 4)], fill=(15, 23, 42), width=2)
    draw.text((bx0 + bar_px + 6, by0 - 7), f"{bar_nm:g} nm", font=font_small, fill=(15, 23, 42))

    # Footer legend bar (SOG colorbar + symbols)
    fy_top = header_h + map_height
    draw.rectangle([(0, fy_top), (map_width, total_h)], fill=(248, 250, 252))
    draw.line([(0, fy_top), (map_width, fy_top)], fill=(216, 226, 238), width=1)

    draw.text((16, fy_top + 13), "SOG (kt):", font=font_lbl, fill=(30, 41, 59))
    bar_x0, bar_w = 88, 190
    for dx in range(bar_w):
        val = sog_lo + (dx / max(1, bar_w - 1)) * (sog_hi - sog_lo)
        col = _sog_color(val, sog_lo, sog_hi)
        draw.line([(bar_x0 + dx, fy_top + 13), (bar_x0 + dx, fy_top + 27)], fill=col, width=1)
    draw.rectangle([(bar_x0, fy_top + 13), (bar_x0 + bar_w, fy_top + 27)], outline=(148, 163, 184), width=1)
    draw.text((bar_x0 + bar_w + 8, fy_top + 13), f"{sog_lo:.1f} → {sog_hi:.1f} kt", font=font_small, fill=(51, 65, 85))

    # Legend dots
    lx = 395
    legend_items = [
        ((22, 163, 74), "Start"),
        ((220, 38, 38), "Finish"),
        ((245, 158, 11), "Rounded Mark"),
        ((124, 58, 237), "Tack"),
        ((14, 116, 144), "Gybe"),
    ]
    for col, lbl in legend_items:
        draw.ellipse((lx, fy_top + 15, lx + 10, fy_top + 25), fill=col)
        draw.text((lx + 14, fy_top + 13), lbl, font=font_small, fill=(51, 65, 85))
        lx += 18 + len(lbl) * 7 + 14

    if has_dem:
        draw.text((map_width - 150, fy_top + 13), "Basemap: NOAA DEM", font=font_small, fill=(100, 116, 139))

    # Write PNG strictly into per-boat isolated subfolder: regattas/<slug>/images/<boat_slug>/
    slug = boat_folder_slug(boat_name)
    sig = hashlib.sha256(
        f"{slug}|{track.race_date}|{race.race_index}|{race.start_timestamp}|{race.finish_timestamp}".encode("utf-8")
    ).hexdigest()[:8]
    fname = f"track_{track.race_date}_r{race.race_index}_{sig}.png"
    images_dir = regatta_dir / "images" / slug
    images_dir.mkdir(parents=True, exist_ok=True)
    out_path = images_dir / fname
    canvas.save(out_path, format="PNG", optimize=True)

    return TelemetryTrackMapRef(
        race_label=race.race_label,
        title=f"{race.race_label}{course_part} GPS Track",
        image_path=f"../images/{slug}/{fname}",
        caption=(
            f"SOG-colored Vakaros GPS track ({race.start_local_label} – {race.finish_local_label}, "
            f"{race.distance_sailed_nm:.2f} nm, avg {race.avg_sog_kts:.2f} kt, peak {race.max_sog_kts:.1f} kt)."
        ),
    )
