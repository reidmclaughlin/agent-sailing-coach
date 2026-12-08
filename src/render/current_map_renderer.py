"""Pure-Python Pillow + NumPy static PNG renderer for bathymetry-modeled tidal current maps."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from src.models.briefing import CourseAreaSpec, ModeledCurrentSnapshotRef
from src.tools.course_area import compute_area_hash
from src.tools.current_model import EvaluatedSnapshotField, ModelEvaluationResult

# Depth color palette (0 m -> 13+ m), matching working/severn_current_viewer.html
_DEPTH_PALETTE = np.array(
    [
        [232, 243, 250],
        [218, 235, 247],
        [203, 226, 243],
        [188, 217, 238],
        [173, 207, 233],
        [158, 196, 227],
        [143, 185, 221],
        [128, 173, 214],
        [113, 161, 206],
        [98, 148, 196],
    ],
    dtype=np.uint8,
)

# Current speed color ramp stops (kt -> RGB), matching working/severn_current_viewer.html
_SPEED_STOPS = (
    (0.00, (40, 30, 120)),
    (0.25, (120, 30, 160)),
    (0.50, (200, 30, 120)),
    (0.75, (230, 70, 30)),
    (1.00, (255, 140, 0)),
)

_LAND_RGB = np.array([239, 235, 225], dtype=np.uint8)
_SHORE_RGB = np.array([128, 134, 126], dtype=np.uint8)

_SLOT_TITLES = {
    "start": "Start Window",
    "mid": "Mid-Race",
    "finish": "Finish Window",
}


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
        ]
    )
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _speed_color(kt: float) -> tuple[int, int, int]:
    f = max(0.0, min(1.0, float(kt)))
    for i in range(len(_SPEED_STOPS) - 1):
        a, ca = _SPEED_STOPS[i]
        b, cb = _SPEED_STOPS[i + 1]
        if a <= f <= b:
            t = (f - a) / max(1e-9, (b - a))
            return (
                int(round(ca[0] + (cb[0] - ca[0]) * t)),
                int(round(ca[1] + (cb[1] - ca[1]) * t)),
                int(round(ca[2] + (cb[2] - ca[2]) * t)),
            )
    return _SPEED_STOPS[-1][1]


def _draw_text_halo(
    draw: ImageDraw.ImageDraw,
    pos: tuple[float, float],
    text: str,
    *,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int] = (17, 24, 39),
    halo: tuple[int, int, int] = (255, 255, 255),
    anchor: str | None = None,
) -> None:
    x, y = pos
    for ox in (-1.5, 0.0, 1.5):
        for oy in (-1.5, 0.0, 1.5):
            if ox == 0.0 and oy == 0.0:
                continue
            draw.text((x + ox, y + oy), text, font=font, fill=halo, anchor=anchor)
    draw.text((x, y), text, font=font, fill=fill, anchor=anchor)


def _draw_arrow(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    vx_east: float,
    vy_north: float,
    kt: float,
) -> None:
    col = _speed_color(kt)
    mag = math.hypot(vx_east, vy_north)
    if kt < 0.01 or mag < 1e-7:
        r_out, r_in = 3.2, 2.0
        draw.ellipse((x - r_out, y - r_out, x + r_out, y + r_out), fill=(255, 255, 255))
        draw.ellipse((x - r_in, y - r_in, x + r_in, y + r_in), fill=col)
        return

    # Image coordinates: +x is East, +y is South (so dy = -vy_north)
    ux = vx_east / mag
    uy = -vy_north / mag

    length = 11.0 + 18.0 * min(kt / 0.85, 1.0)
    hl = 6.5
    hw = 4.2

    x1 = x - ux * (length * 0.5)
    y1 = y - uy * (length * 0.5)
    x2 = x + ux * (length * 0.5)
    y2 = y + uy * (length * 0.5)
    bx = x2 - ux * hl
    by = y2 - uy * hl

    p_left = (bx - uy * hw, by + ux * hw)
    p_right = (bx + uy * hw, by - ux * hw)
    p_left_h = (bx - uy * (hw + 1.5), by + ux * (hw + 1.5))
    p_right_h = (bx + uy * (hw + 1.5), by - ux * (hw + 1.5))
    tip_h = (x2 + ux * 1.4, y2 + uy * 1.4)

    # White halo pass
    draw.line([(x1, y1), (bx, by)], fill=(255, 255, 255), width=5)
    draw.polygon([tip_h, p_left_h, p_right_h], fill=(255, 255, 255))

    # Colored arrow pass
    draw.line([(x1, y1), (bx, by)], fill=col, width=2)
    draw.polygon([(x2, y2), p_left, p_right], fill=col)


def _render_bathymetry_basemap(
    depth_m: np.ndarray,
    wet_mask: np.ndarray,
    out_w: int,
    out_h: int,
) -> Image.Image:
    """Render bathymetry depth bands + land mask + shoreline contour into an RGB PIL Image."""
    h, w = depth_m.shape
    rgb = np.empty((h, w, 3), dtype=np.uint8)
    rgb[:, :] = _LAND_RGB

    # Map depths 0..13+ m into 10 palette bins
    bins = np.clip((depth_m / 13.0 * (len(_DEPTH_PALETTE) - 1)).astype(np.int32), 0, len(_DEPTH_PALETTE) - 1)
    water_colors = _DEPTH_PALETTE[bins]
    rgb[wet_mask] = water_colors[wet_mask]

    # Crisp shoreline edge: land pixels bordering any 4-neighbor wet pixel
    shore = np.zeros((h, w), dtype=bool)
    shore[1:, :] |= (~wet_mask[1:, :]) & wet_mask[:-1, :]
    shore[:-1, :] |= (~wet_mask[:-1, :]) & wet_mask[1:, :]
    shore[:, 1:] |= (~wet_mask[:, 1:]) & wet_mask[:, :-1]
    shore[:, :-1] |= (~wet_mask[:, :-1]) & wet_mask[:, 1:]
    rgb[shore] = _SHORE_RGB

    base_img = Image.fromarray(rgb, mode="RGB")
    return base_img.resize((out_w, out_h), resample=Image.Resampling.BILINEAR)


def _classify_mark_style(mark_id: str, name: str) -> tuple[tuple[int, int, int], str]:
    """Return (fill_rgb, shape_kind) for a race course mark based on its SI description."""
    lower = f"{mark_id} {name}".lower()
    if any(kw in lower for kw in ("inflatable", "dropmark", "drop mark", "marksetbot")) or mark_id.upper().startswith("X"):
        return (234, 88, 12), "diamond"  # Bright orange drop mark
    if "green" in lower or "can \"1" in lower or "can \"7" in lower or "can \"13" in lower:
        return (21, 128, 61), "square"  # Chart green can/buoy
    if "red" in lower or "nun" in lower:
        return (220, 38, 38), "triangle"  # Chart red nun/buoy
    if "yellow" in lower:
        return (234, 179, 8), "circle"  # Yellow special-purpose can
    return (14, 116, 144), "circle"  # Default ocean teal buoy


def _draw_mark_symbol(
    draw: ImageDraw.ImageDraw,
    px: float,
    py: float,
    fill_rgb: tuple[int, int, int],
    shape: str,
) -> None:
    """Draw a high-visibility chart-style course mark symbol with white halo and dark border."""
    r = 7.5
    white = (255, 255, 255, 250)
    dark = (11, 31, 58, 255)
    fill = (*fill_rgb, 255)
    if shape == "diamond":
        ro = r + 2.5
        draw.polygon([(px, py - ro), (px + ro, py), (px, py + ro), (px - ro, py)], fill=white)
        draw.polygon([(px, py - r), (px + r, py), (px, py + r), (px - r, py)], fill=fill, outline=dark)
    elif shape == "triangle":
        ro = r + 2.5
        draw.polygon([(px, py - ro), (px + ro, py + ro * 0.8), (px - ro, py + ro * 0.8)], fill=white)
        draw.polygon([(px, py - r), (px + r, py + r * 0.8), (px - r, py + r * 0.8)], fill=fill, outline=dark)
    elif shape == "square":
        ro = r + 2.0
        draw.rectangle((px - ro, py - ro, px + ro, py + ro), fill=white)
        draw.rectangle((px - r + 1, py - r + 1, px + r - 1, py + r - 1), fill=fill, outline=dark, width=2)
    else:
        ro = r + 2.2
        draw.ellipse((px - ro, py - ro, px + ro, py + ro), fill=white)
        draw.ellipse((px - r, py - r, px + r, py + r), fill=fill, outline=dark, width=2)


def _render_single_snapshot(
    result: ModelEvaluationResult,
    snap: EvaluatedSnapshotField,
    course_area: CourseAreaSpec,
    race_date: str,
    out_path: Path,
    *,
    map_width: int = 840,
) -> None:
    grid = result.basis.grid
    wet_mask = result.basis.wet_mask
    gh, gw = wet_mask.shape

    aspect = (gh * grid.dy_m) / max(1.0, (gw * grid.dx_m))
    map_height = max(460, min(680, int(round(map_width * aspect))))
    footer_h = 74

    base_map = _render_bathymetry_basemap(grid.depth_m, wet_mask, map_width, map_height)
    canvas = Image.new("RGB", (map_width, map_height + footer_h), (255, 255, 255))
    canvas.paste(base_map, (0, 0))
    draw = ImageDraw.Draw(canvas, "RGBA")

    sx = map_width / float(gw)
    sy = map_height / float(gh)

    # Adaptive arrow sampling stride (~30 px in open water, denser in narrow channels)
    stride_c = max(2, int(round(30.0 / max(0.2, sx))))
    stride_r = max(2, int(round(30.0 / max(0.2, sy))))

    for r in range(stride_r // 2, gh, stride_r):
        for c in range(stride_c // 2, gw, stride_c):
            if not wet_mask[r, c]:
                continue
            px = (c + 0.5) * sx
            py = (r + 0.5) * sy
            _draw_arrow(
                draw,
                px,
                py,
                float(snap.vx_mps[r, c]),
                float(snap.vy_mps[r, c]),
                float(snap.speed_kts[r, c]),
            )

    # Fonts
    font_title = _load_font(18, bold=True)
    font_sub = _load_font(13, bold=False)
    font_mark = _load_font(12, bold=True)
    font_small = _load_font(11, bold=False)
    font_small_b = _load_font(11, bold=True)

    # Plot resolved course marks with distinct color-coded marine symbols & readable pill badges
    has_real_marks = any(sp.mark_id not in ("CHAN", "SHOR") for sp in result.summary.spot_currents)
    placed_boxes: list[tuple[float, float, float, float]] = []

    def _box_overlaps(b: tuple[float, float, float, float]) -> bool:
        for ob in placed_boxes:
            if not (b[2] < ob[0] or b[0] > ob[2] or b[3] < ob[1] or b[1] > ob[3]):
                return True
        return False

    for sp in result.summary.spot_currents:
        if has_real_marks and sp.mark_id in ("CHAN", "SHOR"):
            continue
        r_f = (grid.max_lat - sp.latitude) / max(1e-9, (grid.max_lat - grid.min_lat)) * gh
        c_f = (sp.longitude - grid.min_lon) / max(1e-9, (grid.max_lon - grid.min_lon)) * gw
        px = c_f * sx
        py = r_f * sy
        if not (14 <= px <= map_width - 14 and 14 <= py <= map_height - 14):
            continue

        fill_rgb, shape = _classify_mark_style(sp.mark_id, sp.name)
        _draw_mark_symbol(draw, px, py, fill_rgb, shape)

        spot_key = sp.mark_id or sp.name
        spd_val = snap.spot_speeds_kts.get(spot_key)
        if spd_val is None:
            sample = next((s for s in sp.samples if s.slot == snap.slot), None)
            spd_val = sample.speed_kts if sample is not None else None
        spd_txt = f" · {spd_val:.2f}kt" if spd_val is not None else ""
        mark_tag = f"M{sp.mark_id}" if sp.mark_id and sp.mark_id[0].isdigit() else (sp.mark_id or sp.name[:8])
        lbl = f"{mark_tag}{spd_txt}"

        bbox = draw.textbbox((0, 0), lbl, font=font_mark)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pw, ph = tw + 10, th + 6

        # Try candidate offsets around the mark symbol to avoid overlapping neighboring mark badges
        offsets = [
            (11, -ph / 2),          # right
            (-pw - 11, -ph / 2),    # left
            (-pw / 2, -ph - 11),    # above
            (-pw / 2, 11),          # below
            (11, -ph - 8),          # upper-right
            (11, 8),                # lower-right
            (-pw - 11, -ph - 8),    # upper-left
        ]
        chosen_box: tuple[float, float, float, float] | None = None
        for ox, oy in offsets:
            bx1 = max(8.0, min(map_width - pw - 8.0, px + ox))
            by1 = max(78.0, min(map_height - ph - 8.0, py + oy))
            cand = (bx1, by1, bx1 + pw, by1 + ph)
            if not _box_overlaps(cand):
                chosen_box = cand
                break
        if chosen_box is None:
            bx1 = max(8.0, min(map_width - pw - 8.0, px + 11))
            by1 = max(78.0, min(map_height - ph - 8.0, py - ph / 2))
            chosen_box = (bx1, by1, bx1 + pw, by1 + ph)

        placed_boxes.append(chosen_box)
        draw.rounded_rectangle(
            chosen_box,
            radius=4,
            fill=(255, 255, 255, 232),
            outline=(*fill_rgb, 235),
            width=2,
        )
        draw.text((chosen_box[0] + 5, chosen_box[1] + 2), lbl, font=font_mark, fill=(11, 31, 58))

    # Top-left HUD title banner (concise date & time + tide stage so it reads cleanly at half width)
    tide_str = (
        f"Tide {snap.tide_height_ft:.2f} ft MLLW ({snap.tide_trend})"
        if snap.tide_height_ft is not None
        else "Tide N/A"
    )
    line1 = f"{race_date}  {snap.local_time_label}"
    line2 = f"{snap.stage_label}   |   {tide_str}"
    b1 = draw.textbbox((0, 0), line1, font=font_title)
    b2 = draw.textbbox((0, 0), line2, font=font_sub)
    box_w = min(map_width - 92, max(340, int(max(b1[2] - b1[0], b2[2] - b2[0])) + 28))
    draw.rounded_rectangle((12, 12, 12 + box_w, 70), radius=8, fill=(255, 255, 255, 232), outline=(180, 195, 212, 255), width=1)
    draw.text((24, 19), line1, font=font_title, fill=(11, 31, 58))
    draw.text((24, 44), line2, font=font_sub, fill=(45, 62, 84))

    # Top-right North arrow
    nx, ny = map_width - 36, 22
    draw.rounded_rectangle((nx - 20, ny - 8, nx + 20, ny + 54), radius=6, fill=(255, 255, 255, 220), outline=(190, 200, 212, 255), width=1)
    draw.polygon([(nx, ny), (nx + 9, ny + 28), (nx, ny + 22), (nx - 9, ny + 28)], fill=(18, 53, 91))
    draw.text((nx, ny + 40), "N", font=font_mark, fill=(18, 53, 91), anchor="mm")

    # Bottom-right scale bar
    mpp = (gw * grid.dx_m) / float(map_width)
    scale_m = 500
    for cand in (100, 200, 500, 1000, 2000):
        scale_m = cand
        if cand / mpp >= 95:
            break
    sb_px = scale_m / mpp
    sb_x2 = map_width - 20
    sb_x1 = sb_x2 - sb_px
    sb_y = map_height - 24
    draw.rounded_rectangle((sb_x1 - 12, sb_y - 18, sb_x2 + 12, sb_y + 18), radius=6, fill=(255, 255, 255, 225), outline=(190, 200, 212, 255), width=1)
    draw.line([(sb_x1, sb_y - 4), (sb_x2, sb_y - 4)], fill=(17, 24, 39), width=3)
    draw.line([(sb_x1, sb_y - 9), (sb_x1, sb_y + 1)], fill=(17, 24, 39), width=2)
    draw.line([(sb_x2, sb_y - 9), (sb_x2, sb_y + 1)], fill=(17, 24, 39), width=2)
    nm_val = scale_m / 1852.0
    draw.text((sb_x1, sb_y + 3), "0", font=font_small, fill=(17, 24, 39))
    draw.text((sb_x2, sb_y + 3), f"{scale_m} m ({nm_val:.2f} nm)", font=font_small, fill=(17, 24, 39), anchor="ra")

    # Border line separating map and footer legend
    draw.line([(0, map_height), (map_width, map_height)], fill=(203, 213, 225), width=1)

    # Footer legend: Current speed ramp
    fy = map_height + 12
    draw.text((16, fy), "Current Speed (kt)", font=font_small_b, fill=(17, 24, 39))
    bar_x, bar_y, bar_w, bar_h = 16, fy + 18, 170, 14
    for i in range(bar_w):
        c_rgb = _speed_color(i / float(max(1, bar_w - 1)))
        draw.line([(bar_x + i, bar_y), (bar_x + i, bar_y + bar_h)], fill=c_rgb, width=1)
    draw.rectangle((bar_x, bar_y, bar_x + bar_w, bar_y + bar_h), outline=(148, 163, 184), width=1)
    draw.text((bar_x, bar_y + bar_h + 4), "0.0", font=font_small, fill=(71, 85, 105))
    draw.text((bar_x + bar_w // 2, bar_y + bar_h + 4), "0.5", font=font_small, fill=(71, 85, 105), anchor="ma")
    draw.text((bar_x + bar_w, bar_y + bar_h + 4), "1.0+ kt", font=font_small, fill=(71, 85, 105), anchor="ra")

    # Footer legend: Water depth swatches
    dx0 = 212
    draw.text((dx0, fy), "Water Depth (m)", font=font_small_b, fill=(17, 24, 39))
    sw = 16
    for idx, rgb_row in enumerate(_DEPTH_PALETTE):
        x0 = dx0 + idx * sw
        draw.rectangle((x0, bar_y, x0 + sw, bar_y + bar_h), fill=tuple(int(v) for v in rgb_row))
    draw.rectangle((dx0, bar_y, dx0 + len(_DEPTH_PALETTE) * sw, bar_y + bar_h), outline=(148, 163, 184), width=1)
    draw.text((dx0, bar_y + bar_h + 4), "0 m", font=font_small, fill=(71, 85, 105))
    draw.text((dx0 + len(_DEPTH_PALETTE) * sw // 2, bar_y + bar_h + 4), "6 m", font=font_small, fill=(71, 85, 105), anchor="ma")
    draw.text((dx0 + len(_DEPTH_PALETTE) * sw, bar_y + bar_h + 4), "13+ m", font=font_small, fill=(71, 85, 105), anchor="ra")

    # Footer legend: Course marks key & caveat
    note_x = 398
    draw.text((note_x, fy), "Marks:", font=font_small_b, fill=(17, 24, 39))
    key_items = [
        ((21, 128, 61), "square", "Green"),
        ((220, 38, 38), "triangle", "Red"),
        ((234, 179, 8), "circle", "Yellow"),
        ((234, 88, 12), "diamond", "Drop"),
    ]
    kx = note_x + 56
    for col, shp, label in key_items:
        _draw_mark_symbol(draw, kx, fy + 6, col, shp)
        draw.text((kx + 11, fy), label, font=font_small, fill=(51, 65, 85))
        kx += 18 + len(label) * 7 + 12
    draw.text(
        (note_x, fy + 24),
        "Arrows = set direction. Modeled estimate — Not for navigation.",
        font=font_small_b,
        fill=(146, 64, 14),
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(str(out_path), format="PNG", optimize=True)


def render_race_window_current_snapshots(
    result: ModelEvaluationResult,
    course_area: CourseAreaSpec,
    race_date: str,
    images_dir: Path,
) -> list[ModeledCurrentSnapshotRef]:
    """Render hourly static PNG current maps across the race window under `images_dir`."""
    area_hash = compute_area_hash(course_area)
    safe_date = race_date.replace("/", "-")
    refs: list[ModeledCurrentSnapshotRef] = []

    for snap in result.snapshots:
        fname = f"currents_{safe_date}_{area_hash}_{snap.slot}.png"
        out_path = images_dir / fname
        _render_single_snapshot(result, snap, course_area, safe_date, out_path)

        tide_desc = (
            f"Tide {snap.tide_height_ft:.2f} ft MLLW ({snap.tide_trend})"
            if snap.tide_height_ft is not None
            else "Tide height unavailable"
        )
        refs.append(
            ModeledCurrentSnapshotRef(
                slot=snap.slot,
                title=f"{safe_date} — {snap.local_time_label}",
                timestamp=snap.timestamp_dt.isoformat(),
                local_time_label=snap.local_time_label,
                tide_height_ft=snap.tide_height_ft,
                tide_trend=snap.tide_trend,
                stage_label=snap.stage_label,
                image_path=f"../images/{fname}",
                caption=f"{snap.stage_label} · {tide_desc}.",
            )
        )

    return refs
