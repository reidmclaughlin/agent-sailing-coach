"""2D bathymetry-driven depth-conductance (h^(5/3)) tidal current solver and race-window evaluator."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
import numpy as np
from scipy import sparse
from scipy.sparse.linalg import spsolve

from src.models.briefing import (
    CourseAreaSpec,
    CourseMarkLocation,
    ModeledCurrentFieldSummary,
    ModeledCurrentSnapshotRef,
    ModeledSpotCurrent,
    ModeledVectorSample,
)
from src.tools.bathymetry import (
    BathymetryGrid,
    DEFAULT_DEM_CACHE_DIR,
    estimate_upstream_basin_area_km2,
    fetch_bathymetry_dem,
)
from src.tools.course_area import compute_area_hash

KT_PER_MPS = 1.0 / 0.514444
FT_PER_M = 3.28084
MIN_WET_DEPTH_M = 0.30
BASIS_CACHE_VERSION = 3

_COMPASS_16 = (
    "N", "NNE", "NE", "ENE",
    "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW",
    "W", "WNW", "NW", "NNW",
)


def _deg_to_cardinal(deg: float) -> str:
    return _COMPASS_16[int((deg % 360.0) / 22.5 + 0.5) % 16]


def depth_turn_lag_minutes(depth_m: float, max_lag_min: float = 60.0) -> float:
    """Depth-dependent turn lag (minutes): shallow water turns first, deep channels keep momentum."""
    if max_lag_min <= 0.0 or depth_m <= 0.0:
        return 0.0
    frac = min(1.0, math.atan(0.12 * depth_m) / math.atan(0.12 * 12.0))
    return float(max_lag_min * frac)


@dataclass
class SolvedHydraulicBasis:
    """Reusable linear PDE velocity basis fields solved once per bathymetry domain."""

    grid: BathymetryGrid
    wet_mask: np.ndarray  # (H, W) bool — active connected water domain
    open_bay_mask: np.ndarray  # (H, W) bool
    upstream_cut_mask: np.ndarray  # (H, W) bool
    local_vx: np.ndarray  # (H, W) float32 — m/s per unit d(eta)/dt (m/s), East+
    local_vy: np.ndarray  # (H, W) float32 — m/s per unit d(eta)/dt (m/s), North+
    up_vx: np.ndarray  # (H, W) float32 — m/s per (km^2 * d(eta)/dt)
    up_vy: np.ndarray  # (H, W) float32 — m/s per (km^2 * d(eta)/dt)
    reg_e_vx: np.ndarray  # (H, W) float32 — response to 1 m/s East regional bay current
    reg_e_vy: np.ndarray  # (H, W) float32
    reg_n_vx: np.ndarray  # (H, W) float32 — response to 1 m/s North regional bay current
    reg_n_vy: np.ndarray  # (H, W) float32
    bay_weight: np.ndarray  # (H, W) float32 in [0, 1]
    regime: Literal["estuary_river", "open_bay_blended"]
    upstream_area_km2: float | None
    upstream_area_source: Literal["config", "auto_coarse_dem", "none"]
    wet_cell_count: int


@dataclass
class EvaluatedSnapshotField:
    """Full 2D evaluated current vector field for a single snapshot timestamp (passed to PNG renderer)."""

    slot: str  # e.g., "1200", "1300", "1400"
    timestamp_dt: datetime
    local_time_label: str
    tide_height_ft: float | None
    tide_rate_mps: float
    tide_trend: str
    stage_label: str
    vx_mps: np.ndarray  # (H, W) East+
    vy_mps: np.ndarray  # (H, W) North+
    speed_kts: np.ndarray  # (H, W)
    spot_speeds_kts: dict[str, float]  # mark_id/name -> local modeled speed at this hour


@dataclass
class ModelEvaluationResult:
    summary: ModeledCurrentFieldSummary
    basis: SolvedHydraulicBasis
    snapshots: list[EvaluatedSnapshotField]
    course_area: CourseAreaSpec | None = None


def _extract_main_connected_wet_mask(
    grid: BathymetryGrid,
    anchor_lat: float,
    anchor_lon: float,
    marks: list[CourseMarkLocation],
) -> np.ndarray:
    """Keep the connected wet component containing the course marks / nearest to venue anchor."""
    raw_wet = grid.depth_m >= MIN_WET_DEPTH_M
    h, w = raw_wet.shape
    labels = np.zeros((h, w), dtype=np.int32)
    comp_sizes: dict[int, int] = {}
    cur_label = 0

    for r in range(h):
        for c in range(w):
            if raw_wet[r, c] and labels[r, c] == 0:
                cur_label += 1
                q: deque[tuple[int, int]] = deque([(r, c)])
                labels[r, c] = cur_label
                sz = 0
                while q:
                    cr, cc = q.popleft()
                    sz += 1
                    for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                        nr, nc = cr + dr, cc + dc
                        if 0 <= nr < h and 0 <= nc < w and raw_wet[nr, nc] and labels[nr, nc] == 0:
                            labels[nr, nc] = cur_label
                            q.append((nr, nc))
                comp_sizes[cur_label] = sz

    if not comp_sizes:
        return np.zeros((h, w), dtype=bool)

    # Vote by resolved course marks; fall back to largest component (if >= 20% of wet cells) or nearest to anchor
    votes: dict[int, int] = {}
    for m in marks:
        mr, mc = grid.lat_lon_to_rc(m.latitude, m.longitude)
        lbl = int(labels[mr, mc])
        if lbl > 0:
            votes[lbl] = votes.get(lbl, 0) + 1

    if votes:
        chosen = max(votes.items(), key=lambda kv: (kv[1], comp_sizes.get(kv[0], 0)))[0]
        # Ensure we didn't pick a tiny isolated pond if a massive navigable body exists
        largest_lbl = max(comp_sizes.items(), key=lambda kv: kv[1])[0]
        if comp_sizes[chosen] < 0.05 * comp_sizes[largest_lbl]:
            chosen = largest_lbl
    else:
        chosen = max(comp_sizes.items(), key=lambda kv: kv[1])[0]

    return labels == chosen


def _classify_boundaries(
    grid: BathymetryGrid,
    wet_mask: np.ndarray,
    bay_station_lat_lon: tuple[float, float] | None,
) -> tuple[np.ndarray, np.ndarray, Literal["estuary_river", "open_bay_blended"], tuple[float, float, float, float] | None]:
    """Partition outer-edge wet cells into open-bay Dirichlet boundary vs. optional narrow upstream river cut.

    Returns `(open_bay_mask, upstream_cut_mask, regime, cut_info)` where `cut_info` is
    `(cut_lat, cut_lon, inward_lat_step, inward_lon_step)` if an upstream cut exists.
    """
    h, w = wet_mask.shape
    edge_mask = np.zeros((h, w), dtype=bool)
    edge_mask[0, :] = wet_mask[0, :]
    edge_mask[h - 1, :] = wet_mask[h - 1, :]
    edge_mask[:, 0] = wet_mask[:, 0]
    edge_mask[:, w - 1] = wet_mask[:, w - 1]

    # Group outer-edge wet cells into 8-connected components along the perimeter
    visited = np.zeros((h, w), dtype=bool)
    components: list[list[tuple[int, int]]] = []
    for r in range(h):
        for c in range(w):
            if edge_mask[r, c] and not visited[r, c]:
                q: deque[tuple[int, int]] = deque([(r, c)])
                visited[r, c] = True
                comp: list[tuple[int, int]] = []
                while q:
                    cr, cc = q.popleft()
                    comp.append((cr, cc))
                    for dr in (-1, 0, 1):
                        for dc in (-1, 0, 1):
                            if dr == 0 and dc == 0:
                                continue
                            nr, nc = cr + dr, cc + dc
                            if 0 <= nr < h and 0 <= nc < w and edge_mask[nr, nc] and not visited[nr, nc]:
                                visited[nr, nc] = True
                                q.append((nr, nc))
                components.append(comp)

    open_bay_mask = np.zeros((h, w), dtype=bool)
    upstream_cut_mask = np.zeros((h, w), dtype=bool)

    if not components:
        # Degenerate closed lake/pond — pick deepest cell as reference potential
        deepest = np.unravel_index(int(np.argmax(grid.depth_m * wet_mask)), (h, w))
        open_bay_mask[deepest] = True
        return open_bay_mask, upstream_cut_mask, "estuary_river", None

    # Sort components by total hydraulic conveyance (sum of h^(5/3)) descending
    comp_stats: list[tuple[float, float, int, list[tuple[int, int]]]] = []
    for comp in components:
        rows = np.array([p[0] for p in comp])
        cols = np.array([p[1] for p in comp])
        conv = float(np.sum(np.maximum(grid.depth_m[rows, cols], MIN_WET_DEPTH_M) ** (5.0 / 3.0)))
        mean_lat, mean_lon = grid.rc_to_lat_lon(float(np.mean(rows)), float(np.mean(cols)))
        dist_bay = 0.0
        if bay_station_lat_lon is not None:
            dist_bay = math.hypot(mean_lat - bay_station_lat_lon[0], (mean_lon - bay_station_lat_lon[1]) * math.cos(math.radians(mean_lat)))
        comp_stats.append((conv, dist_bay, len(comp), comp))

    total_edge_cells = sum(item[2] for item in comp_stats)
    perimeter = 2 * (h + w)

    # Identify primary open-bay boundary: prefer the widest mouth (and closest to NOAA Bay current station)
    comp_stats.sort(key=lambda item: (-item[2], item[1], -item[0]))
    primary_n = comp_stats[0][2]
    primary_dist = comp_stats[0][1]
    bay_comps: list[list[tuple[int, int]]] = [comp_stats[0][3]]
    candidate_upstream: list[tuple[float, int, list[tuple[int, int]]]] = []

    for conv, dist_bay, n_cells, comp in comp_stats[1:]:
        # A separated boundary segment narrower than the primary open-bay mouth (and not dramatically closer
        # to the Bay current station) is an inland river/estuary cut rather than a second open ocean.
        is_narrower = n_cells <= max(8, int(0.55 * primary_n)) and n_cells <= int(0.22 * perimeter)
        is_inland = (bay_station_lat_lon is None) or (dist_bay >= primary_dist * 0.9)
        if is_narrower and is_inland and n_cells >= 3:
            candidate_upstream.append((conv, n_cells, comp))
        else:
            bay_comps.append(comp)

    for comp in bay_comps:
        for r, c in comp:
            open_bay_mask[r, c] = True

    cut_info: tuple[float, float, float, float] | None = None
    if candidate_upstream:
        # Pick the strongest narrow river cut as the primary upstream estuary boundary
        candidate_upstream.sort(key=lambda x: -x[0])
        top_cut = candidate_upstream[0][2]
        for r, c in top_cut:
            upstream_cut_mask[r, c] = True
        rows = np.array([p[0] for p in top_cut])
        cols = np.array([p[1] for p in top_cut])
        cut_lat, cut_lon = grid.rc_to_lat_lon(float(np.mean(rows)), float(np.mean(cols)))
        # Compute outward step direction (pointing OUTSIDE the inner bbox into the upstream river)
        lat_step = 0.0
        lon_step = 0.0
        if np.mean(rows) < 0.15 * h:
            lat_step = 0.004  # north edge -> step north
        elif np.mean(rows) > 0.85 * h:
            lat_step = -0.004  # south edge -> step south
        if np.mean(cols) < 0.15 * w:
            lon_step = -0.005  # west edge -> step west
        elif np.mean(cols) > 0.85 * w:
            lon_step = 0.005  # east edge -> step east
        cut_info = (cut_lat, cut_lon, lat_step, lon_step)

    # Regime classification: open bay if >35% of perimeter is open water and no narrow river cut dominates
    wet_frac = float(np.count_nonzero(wet_mask)) / float(h * w)
    edge_frac = float(np.count_nonzero(open_bay_mask)) / float(perimeter)
    if edge_frac >= 0.35 and wet_frac >= 0.45 and not candidate_upstream:
        regime: Literal["estuary_river", "open_bay_blended"] = "open_bay_blended"
    else:
        regime = "estuary_river"

    return open_bay_mask, upstream_cut_mask, regime, cut_info


def _compute_bay_blend_weight(
    grid: BathymetryGrid,
    wet_mask: np.ndarray,
    open_bay_mask: np.ndarray,
    regime: Literal["estuary_river", "open_bay_blended"],
) -> np.ndarray:
    """Compute smooth spatial blend weight w in [0, 1] from distance to the open-bay boundary."""
    h, w = wet_mask.shape
    dist_m = np.full((h, w), np.inf, dtype=np.float32)
    q: deque[tuple[int, int]] = deque()
    for r, c in np.argwhere(open_bay_mask):
        dist_m[r, c] = 0.0
        q.append((int(r), int(c)))

    step_dy = float(grid.dy_m)
    step_dx = float(grid.dx_m)
    while q:
        r, c = q.popleft()
        d0 = float(dist_m[r, c])
        for dr, dc, step in ((-1, 0, step_dy), (1, 0, step_dy), (0, -1, step_dx), (0, 1, step_dx)):
            nr, nc = r + dr, c + dc
            if 0 <= nr < h and 0 <= nc < w and wet_mask[nr, nc]:
                nd = d0 + step
                if nd < dist_m[nr, nc]:
                    dist_m[nr, nc] = nd
                    q.append((nr, nc))

    finite_dists = dist_m[wet_mask & np.isfinite(dist_m)]
    max_d = float(np.max(finite_dists)) if finite_dists.size else 1000.0
    if regime == "open_bay_blended":
        # Open bay: regional through-flow dominates everywhere except deep inside sheltered coves
        scale = max(1200.0, 0.55 * max_d)
        w_arr = np.where(wet_mask, np.clip(0.35 + 0.65 * np.exp(-((dist_m / scale) ** 2)), 0.0, 1.0), 0.0)
    else:
        # Estuary/river: bay current transitions smoothly over ~1.4 km from open-bay boundary to 0 inside river
        transition_m = max(900.0, min(2200.0, 0.35 * max_d))
        t = np.clip(dist_m / transition_m, 0.0, 1.0)
        # Smoothstep falloff: 1 at bay edge, 0 beyond transition_m inland
        w_arr = np.where(wet_mask, 1.0 - (3.0 * t * t - 2.0 * t * t * t), 0.0)
    return w_arr.astype(np.float32)


def _assemble_laplacian_and_solve(
    grid: BathymetryGrid,
    wet_mask: np.ndarray,
    open_bay_mask: np.ndarray,
    upstream_cut_mask: np.ndarray,
    bay_weight: np.ndarray,
) -> tuple[
    np.ndarray, np.ndarray,
    np.ndarray, np.ndarray,
    np.ndarray, np.ndarray,
    np.ndarray, np.ndarray,
]:
    """Assemble and solve the sparse h^(5/3) conductance Laplacian for local, upstream, and regional bases."""
    h, w = wet_mask.shape
    wet_coords = np.argwhere(wet_mask)
    n_wet = len(wet_coords)
    if n_wet == 0:
        z = np.zeros((h, w), dtype=np.float32)
        return z, z, z, z, z, z, z, z

    idx_map = np.full((h, w), -1, dtype=np.int32)
    idx_map[wet_coords[:, 0], wet_coords[:, 1]] = np.arange(n_wet, dtype=np.int32)

    depth_safe = np.maximum(grid.depth_m, MIN_WET_DEPTH_M).astype(np.float64)
    dx = float(grid.dx_m)
    dy = float(grid.dy_m)
    cell_area = dx * dy

    rows_coo: list[int] = []
    cols_coo: list[int] = []
    vals_coo: list[float] = []

    is_dirichlet = open_bay_mask[wet_coords[:, 0], wet_coords[:, 1]]

    # Build sparse matrix L where (L phi)_i = sum_j G_ij (phi_i - phi_j) for interior cells,
    # and (L phi)_i = phi_i for Dirichlet open-bay boundary cells.
    for k in range(n_wet):
        r = int(wet_coords[k, 0])
        c = int(wet_coords[k, 1])
        if is_dirichlet[k]:
            rows_coo.append(k)
            cols_coo.append(k)
            vals_coo.append(1.0)
            continue

        diag = 0.0
        h_i = float(depth_safe[r, c])
        # East/West neighbors
        for dc in (-1, 1):
            nc = c + dc
            if 0 <= nc < w:
                nk = int(idx_map[r, nc])
                if nk >= 0:
                    h_bar = 0.5 * (h_i + float(depth_safe[r, nc]))
                    g = (h_bar ** (5.0 / 3.0)) * (dy / dx)
                    diag += g
                    rows_coo.append(k)
                    cols_coo.append(nk)
                    vals_coo.append(-g)
        # North/South neighbors
        for dr in (-1, 1):
            nr = r + dr
            if 0 <= nr < h:
                nk = int(idx_map[nr, c])
                if nk >= 0:
                    h_bar = 0.5 * (h_i + float(depth_safe[nr, c]))
                    g = (h_bar ** (5.0 / 3.0)) * (dx / dy)
                    diag += g
                    rows_coo.append(k)
                    cols_coo.append(nk)
                    vals_coo.append(-g)

        rows_coo.append(k)
        cols_coo.append(k)
        vals_coo.append(diag if diag > 0.0 else 1.0)

    L = sparse.csc_matrix((vals_coo, (rows_coo, cols_coo)), shape=(n_wet, n_wet))

    # Build RHS matrix for all 4 linear solves simultaneously (single LU factorization via spsolve!)
    # Col 0: Local tidal prism (unit d(eta)/dt = 1 m/s -> -cell_area inside, 0 on open bay)
    rhs_local = np.where(is_dirichlet, 0.0, -cell_area)

    # Col 1: Upstream estuary prism (1 km^2 = 1e6 m^2 distributed proportional to h^(5/3) along upstream_cut_mask)
    rhs_up = np.zeros(n_wet, dtype=np.float64)
    up_indices = np.where(upstream_cut_mask[wet_coords[:, 0], wet_coords[:, 1]] & (~is_dirichlet))[0]
    if up_indices.size > 0:
        up_h = depth_safe[wet_coords[up_indices, 0], wet_coords[up_indices, 1]]
        weights = up_h ** (5.0 / 3.0)
        w_sum = float(np.sum(weights))
        if w_sum > 0.0:
            rhs_up[up_indices] = -1.0e6 * (weights / w_sum)

    # Col 2 & 3: Regional through-flow potentials driven by unit East/North boundary gradient
    x_m = (wet_coords[:, 1].astype(np.float64) - 0.5 * w) * dx
    y_m = (0.5 * h - wet_coords[:, 0].astype(np.float64)) * dy  # North+
    rhs_reg_e = np.where(is_dirichlet, -x_m, 0.0)
    rhs_reg_n = np.where(is_dirichlet, -y_m, 0.0)

    rhs_all = np.column_stack([rhs_local, rhs_up, rhs_reg_e, rhs_reg_n])
    sol_all = spsolve(L, rhs_all)
    if sol_all.ndim == 1:
        sol_all = sol_all.reshape(-1, 1)

    def _phi_to_velocity(phi_vec: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        phi = np.full((h, w), np.nan, dtype=np.float64)
        phi[wet_coords[:, 0], wet_coords[:, 1]] = phi_vec
        vx = np.zeros((h, w), dtype=np.float32)
        vy = np.zeros((h, w), dtype=np.float32)

        # East-West staggered face fluxes: flux East from c to c+1 is h_bar^(5/3) * (phi[c] - phi[c+1]) / dx
        wet_ew = wet_mask[:, :-1] & wet_mask[:, 1:]
        h_ew = 0.5 * (depth_safe[:, :-1] + depth_safe[:, 1:])
        q_ew = np.where(wet_ew, (h_ew ** (5.0 / 3.0)) * (phi[:, :-1] - phi[:, 1:]) / dx, 0.0)

        qx = np.zeros((h, w), dtype=np.float64)
        qx[:, :-1] += 0.5 * q_ew
        qx[:, 1:] += 0.5 * q_ew

        # North-South staggered face fluxes: row r-1 is North of row r -> flux North is h_bar^(5/3) * (phi[r] - phi[r-1]) / dy
        wet_ns = wet_mask[:-1, :] & wet_mask[1:, :]
        h_ns = 0.5 * (depth_safe[:-1, :] + depth_safe[1:, :])
        q_ns = np.where(wet_ns, (h_ns ** (5.0 / 3.0)) * (phi[1:, :] - phi[:-1, :]) / dy, 0.0)

        qy = np.zeros((h, w), dtype=np.float64)
        qy[1:, :] += 0.5 * q_ns
        qy[:-1, :] += 0.5 * q_ns

        vx[wet_mask] = (qx[wet_mask] / depth_safe[wet_mask]).astype(np.float32)
        vy[wet_mask] = (qy[wet_mask] / depth_safe[wet_mask]).astype(np.float32)
        return vx, vy

    local_vx, local_vy = _phi_to_velocity(sol_all[:, 0])
    up_vx, up_vy = _phi_to_velocity(sol_all[:, 1])
    reg_e_vx, reg_e_vy = _phi_to_velocity(sol_all[:, 2])
    reg_n_vx, reg_n_vy = _phi_to_velocity(sol_all[:, 3])

    # Normalize regional through-flow bases strictly over open-bay deep water (bay_weight >= 0.5)
    # so open-bay channels match ~1.0x the NOAA Bay station speed while shallow shoals slow via h^(2/3).
    open_water = wet_mask & (bay_weight >= 0.5)
    if np.count_nonzero(open_water) < 20:
        open_water = wet_mask
    bay_depth_thresh = float(np.percentile(grid.depth_m[open_water], 60))
    bay_zone = open_water & (grid.depth_m >= bay_depth_thresh)
    for rvx, rvy in ((reg_e_vx, reg_e_vy), (reg_n_vx, reg_n_vy)):
        mags = np.hypot(rvx[bay_zone], rvy[bay_zone]) if np.any(bay_zone) else np.hypot(rvx[open_water], rvy[open_water])
        pos_mags = mags[mags > 1e-6]
        scale = float(np.median(pos_mags)) if pos_mags.size else 1.0
        if scale > 1e-6:
            rvx /= scale
            rvy /= scale
        # Clamp extreme numerical spikes at sharp 1-cell capes/corners
        mag_all = np.hypot(rvx, rvy)
        over = mag_all > 1.8
        if np.any(over):
            rvx[over] *= (1.8 / mag_all[over])
            rvy[over] *= (1.8 / mag_all[over])

    return local_vx, local_vy, up_vx, up_vy, reg_e_vx, reg_e_vy, reg_n_vx, reg_n_vy


def solve_or_load_hydraulic_basis(
    grid: BathymetryGrid,
    course_area: CourseAreaSpec,
    *,
    bay_station_lat_lon: tuple[float, float] | None = None,
    cache_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    as_of: datetime | None = None,
    warnings: list[str] | None = None,
) -> SolvedHydraulicBasis:
    """Solve (or load cached) 2D h^(5/3) hydraulic velocity basis fields for `grid`."""
    warn_list = warnings if warnings is not None else []
    eff_cache = cache_dir or DEFAULT_DEM_CACHE_DIR
    area_hash = compute_area_hash(course_area)
    basis_path = eff_cache / f"basis_{grid.cache_key}_{area_hash}_v{BASIS_CACHE_VERSION}.npz"

    if basis_path.exists():
        try:
            with np.load(basis_path, allow_pickle=False) as npz:
                regime_str = str(npz["regime"].item())
                up_val = float(npz["upstream_area_km2"].item())
                up_src = str(npz["upstream_area_source"].item())
                return SolvedHydraulicBasis(
                    grid=grid,
                    wet_mask=npz["wet_mask"].astype(bool),
                    open_bay_mask=npz["open_bay_mask"].astype(bool),
                    upstream_cut_mask=npz["upstream_cut_mask"].astype(bool),
                    local_vx=npz["local_vx"].astype(np.float32),
                    local_vy=npz["local_vy"].astype(np.float32),
                    up_vx=npz["up_vx"].astype(np.float32),
                    up_vy=npz["up_vy"].astype(np.float32),
                    reg_e_vx=npz["reg_e_vx"].astype(np.float32),
                    reg_e_vy=npz["reg_e_vy"].astype(np.float32),
                    reg_n_vx=npz["reg_n_vx"].astype(np.float32),
                    reg_n_vy=npz["reg_n_vy"].astype(np.float32),
                    bay_weight=npz["bay_weight"].astype(np.float32),
                    regime="open_bay_blended" if regime_str == "open_bay_blended" else "estuary_river",
                    upstream_area_km2=up_val if up_val >= 0.0 else None,
                    upstream_area_source=up_src if up_src in ("config", "auto_coarse_dem", "none") else "none",  # type: ignore[arg-type]
                    wet_cell_count=int(np.count_nonzero(npz["wet_mask"])),
                )
        except Exception:
            pass

    center_lat = 0.5 * (course_area.min_lat + course_area.max_lat)
    center_lon = 0.5 * (course_area.min_lon + course_area.max_lon)
    wet_mask = _extract_main_connected_wet_mask(grid, center_lat, center_lon, course_area.marks)
    open_bay_mask, upstream_cut_mask, regime, cut_info = _classify_boundaries(
        grid, wet_mask, bay_station_lat_lon
    )
    bay_weight = _compute_bay_blend_weight(grid, wet_mask, open_bay_mask, regime)

    # Determine upstream tidal basin area
    up_area: float | None = None
    up_src: Literal["config", "auto_coarse_dem", "none"] = "none"
    if course_area.upstream_area_km2 is not None and course_area.upstream_area_km2 >= 0.0:
        up_area = float(course_area.upstream_area_km2)
        up_src = "config"
    elif cut_info is not None:
        est = estimate_upstream_basin_area_km2(
            (grid.min_lon, grid.min_lat, grid.max_lon, grid.max_lat),
            cut_info[0],
            cut_info[1],
            cut_info[2],
            cut_info[3],
            cache_dir=eff_cache,
            http_client=http_client,
            as_of=as_of,
            warnings=warn_list,
        )
        if est is not None:
            up_area = est
            up_src = "auto_coarse_dem"

    (
        local_vx, local_vy,
        up_vx, up_vy,
        reg_e_vx, reg_e_vy,
        reg_n_vx, reg_n_vy,
    ) = _assemble_laplacian_and_solve(grid, wet_mask, open_bay_mask, upstream_cut_mask, bay_weight)

    basis = SolvedHydraulicBasis(
        grid=grid,
        wet_mask=wet_mask,
        open_bay_mask=open_bay_mask,
        upstream_cut_mask=upstream_cut_mask,
        local_vx=local_vx,
        local_vy=local_vy,
        up_vx=up_vx,
        up_vy=up_vy,
        reg_e_vx=reg_e_vx,
        reg_e_vy=reg_e_vy,
        reg_n_vx=reg_n_vx,
        reg_n_vy=reg_n_vy,
        bay_weight=bay_weight,
        regime=regime,
        upstream_area_km2=up_area,
        upstream_area_source=up_src,
        wet_cell_count=int(np.count_nonzero(wet_mask)),
    )

    try:
        eff_cache.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(
            basis_path,
            wet_mask=wet_mask,
            open_bay_mask=open_bay_mask,
            upstream_cut_mask=upstream_cut_mask,
            local_vx=local_vx,
            local_vy=local_vy,
            up_vx=up_vx,
            up_vy=up_vy,
            reg_e_vx=reg_e_vx,
            reg_e_vy=reg_e_vy,
            reg_n_vx=reg_n_vx,
            reg_n_vy=reg_n_vy,
            bay_weight=bay_weight,
            regime=np.array(regime),
            upstream_area_km2=np.array(up_area if up_area is not None else -1.0),
            upstream_area_source=np.array(up_src),
        )
    except Exception:
        pass

    return basis


@dataclass
class TideForcingSeries:
    """3-day 6-minute NOAA tide heights (meters MLLW) indexed in minutes relative to race-day midnight."""

    minutes: np.ndarray  # sorted float64 minutes relative to race_date 00:00 local
    levels_m: np.ndarray  # float64 meters MLLW
    max_rate_mps: float

    def level_at(self, m: float) -> float:
        if self.minutes.size == 0:
            return 0.0
        return float(np.interp(m, self.minutes, self.levels_m))

    def rate_at(self, m: float) -> float:
        """Centered 48-minute finite-difference rate d(eta)/dt in m/s (matches severn_current_viewer.html)."""
        if self.minutes.size < 2:
            return 0.0
        return (self.level_at(m + 24.0) - self.level_at(m - 24.0)) / (48.0 * 60.0)


@dataclass
class BayCurrentForcingSeries:
    """3-day NOAA max/slack current events indexed in minutes relative to race-day midnight."""

    event_minutes: list[float]
    event_signed_kts: list[float]
    flood_dir_deg: float
    ebb_dir_deg: float

    def signed_kts_at(self, m: float) -> float:
        ev_t = self.event_minutes
        ev_v = self.event_signed_kts
        if len(ev_t) < 2:
            return 0.0
        for i in range(len(ev_t) - 1):
            a_t, b_t = ev_t[i], ev_t[i + 1]
            if a_t <= m <= b_t:
                span = max(1e-6, b_t - a_t)
                f = (m - a_t) / span
                a_v, b_v = ev_v[i], ev_v[i + 1]
                if a_v == 0.0 and b_v != 0.0:
                    return b_v * math.sin(f * math.pi / 2.0)
                if b_v == 0.0 and a_v != 0.0:
                    return a_v * math.cos(f * math.pi / 2.0)
                if a_v == 0.0 and b_v == 0.0:
                    return 0.0
                return a_v + (b_v - a_v) * f
        return 0.0

    def vector_mps_at(self, m: float) -> tuple[float, float]:
        """Return (vx_east_mps, vy_north_mps) at minute `m`."""
        kt = self.signed_kts_at(m)
        if abs(kt) < 1e-6:
            return 0.0, 0.0
        ang_rad = math.radians(self.flood_dir_deg if kt >= 0.0 else self.ebb_dir_deg)
        spd_mps = abs(kt) / KT_PER_MPS
        return spd_mps * math.sin(ang_rad), spd_mps * math.cos(ang_rad)


def _evaluate_field_at_minute(
    basis: SolvedHydraulicBasis,
    tide_series: TideForcingSeries | None,
    bay_series: BayCurrentForcingSeries | None,
    minute: float,
    lag_max_min: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Evaluate 2D velocity field (vx_east_mps, vy_north_mps) at `minute` with depth-dependent turn lag."""
    h, w = basis.wet_mask.shape
    vx = np.zeros((h, w), dtype=np.float32)
    vy = np.zeros((h, w), dtype=np.float32)

    depths = basis.grid.depth_m
    up_area = float(basis.upstream_area_km2 or 0.0)
    bw = basis.bay_weight

    # Quantize depth lag into 5-minute forcing bins (identical optimization to severn_current_viewer.html)
    lag_grid = np.zeros((h, w), dtype=np.int32)
    if lag_max_min > 0.0:
        frac = np.minimum(1.0, np.arctan(0.12 * depths) / math.atan(0.12 * 12.0))
        lag_grid = np.round((lag_max_min * frac) / 5.0).astype(np.int32)

    unique_bins = np.unique(lag_grid[basis.wet_mask])
    for b in unique_bins:
        mask_b = basis.wet_mask & (lag_grid == int(b))
        t_eff = minute - float(b) * 5.0
        rate = tide_series.rate_at(t_eff) if tide_series is not None else 0.0
        bay_vx, bay_vy = bay_series.vector_mps_at(t_eff) if bay_series is not None else (0.0, 0.0)

        river_vx = rate * (basis.local_vx[mask_b] + up_area * basis.up_vx[mask_b])
        river_vy = rate * (basis.local_vy[mask_b] + up_area * basis.up_vy[mask_b])

        reg_vx = bay_vx * basis.reg_e_vx[mask_b] + bay_vy * basis.reg_n_vx[mask_b]
        reg_vy = bay_vx * basis.reg_e_vy[mask_b] + bay_vy * basis.reg_n_vy[mask_b]

        w_b = bw[mask_b]
        if bay_series is not None:
            vx[mask_b] = ((1.0 - w_b) * river_vx + w_b * reg_vx).astype(np.float32)
            vy[mask_b] = ((1.0 - w_b) * river_vy + w_b * reg_vy).astype(np.float32)
        else:
            vx[mask_b] = river_vx.astype(np.float32)
            vy[mask_b] = river_vy.astype(np.float32)

    return vx, vy


def _stage_label(rate_mps: float, max_rate_mps: float, bay_kt: float | None = None) -> tuple[str, Literal["flood", "ebb", "slack"]]:
    if max_rate_mps > 1e-7:
        ratio = abs(rate_mps) / max_rate_mps
        if ratio < 0.12:
            return "Slack water", "slack"
        if rate_mps > 0:
            return "Flood (rising tide)", "flood"
        return "Ebb (falling tide)", "ebb"
    if bay_kt is not None:
        if abs(bay_kt) < 0.05:
            return "Slack water", "slack"
        return ("Flood", "flood") if bay_kt > 0 else ("Ebb", "ebb")
    return "Slack water", "slack"


def _sample_spot_neighborhood(
    grid: BathymetryGrid,
    wet_mask: np.ndarray,
    lat: float,
    lon: float,
    radius_px: int = 2,
) -> tuple[list[tuple[int, int]], float]:
    """Return wet grid cells near (lat, lon) and their mean depth in meters."""
    r0, c0 = grid.lat_lon_to_rc(lat, lon)
    h, w = wet_mask.shape
    cells: list[tuple[int, int]] = []
    for rad in (radius_px, radius_px + 3, radius_px + 6):
        cells = []
        for dr in range(-rad, rad + 1):
            for dc in range(-rad, rad + 1):
                nr, nc = r0 + dr, c0 + dc
                if 0 <= nr < h and 0 <= nc < w and wet_mask[nr, nc]:
                    cells.append((nr, nc))
        if cells:
            break
    if not cells:
        return [], 0.0
    depths = [float(grid.depth_m[r, c]) for r, c in cells]
    return cells, float(np.mean(depths))


def _auto_probe_zones(grid: BathymetryGrid, wet_mask: np.ndarray) -> list[CourseMarkLocation]:
    """Generate automatic Deep Channel and Shallow Nearshore probe zones for tactical relief context."""
    wet_depths = grid.depth_m[wet_mask]
    if wet_depths.size < 20:
        return []
    h, w = wet_mask.shape
    # Avoid outer 10% border cells
    inner = wet_mask.copy()
    inner[: max(1, h // 10), :] = False
    inner[h - max(1, h // 10) :, :] = False
    inner[:, : max(1, w // 10)] = False
    inner[:, w - max(1, w // 10) :] = False
    use_mask = inner if np.count_nonzero(inner) >= 20 else wet_mask

    depths_u = grid.depth_m[use_mask]
    deep_thresh = float(np.percentile(depths_u, 85))
    deep_rc = np.argwhere(use_mask & (grid.depth_m >= deep_thresh))
    shallow_rc = np.argwhere(use_mask & (grid.depth_m >= 0.8) & (grid.depth_m <= 2.2))

    zones: list[CourseMarkLocation] = []
    if deep_rc.size > 0:
        med_r, med_c = deep_rc[len(deep_rc) // 2]
        lat, lon = grid.rc_to_lat_lon(float(med_r), float(med_c))
        zones.append(
            CourseMarkLocation(
                mark_id="CHAN",
                name="Main Channel (deep probe)",
                latitude=lat,
                longitude=lon,
                source="auto_zone",
            )
        )
    if shallow_rc.size > 0:
        med_r, med_c = shallow_rc[len(shallow_rc) // 2]
        lat, lon = grid.rc_to_lat_lon(float(med_r), float(med_c))
        zones.append(
            CourseMarkLocation(
                mark_id="SHOR",
                name="Shallow Relief Zone (1–2 m)",
                latitude=lat,
                longitude=lon,
                source="auto_zone",
            )
        )
    return zones


def _recenter_fallback_bbox_over_water(
    course_area: CourseAreaSpec,
    initial_grid: BathymetryGrid,
    *,
    target_max_px: int,
    cache_dir: Path,
    http_client: httpx.Client | None,
    as_of: datetime | None,
    warnings: list[str],
    min_wet_fraction: float = 0.52,
    max_shift_nm: float = 2.5,
) -> tuple[BathymetryGrid, CourseAreaSpec]:
    """When a `venue_fallback` box lands mostly on land (e.g., shoreline yacht club geocoded inland),
    automatically shift the bounding box toward the navigable water centroid so the chart frames the sailing area."""
    best_grid = initial_grid
    best_area = course_area

    def _wet_fraction(g: BathymetryGrid) -> float:
        return float(np.count_nonzero(g.depth_m >= 0.5)) / float(max(1, g.depth_m.size))

    best_frac = _wet_fraction(best_grid)
    if best_frac >= min_wet_fraction:
        return best_grid, best_area

    orig_lat = 0.5 * (course_area.min_lat + course_area.max_lat)
    orig_lon = 0.5 * (course_area.min_lon + course_area.max_lon)
    half_lat = 0.5 * (course_area.max_lat - course_area.min_lat)
    half_lon = 0.5 * (course_area.max_lon - course_area.min_lon)
    cos_lat = max(0.2, math.cos(math.radians(orig_lat)))
    max_dlat = max_shift_nm / 60.0
    max_dlon = max_shift_nm / (60.0 * cos_lat)

    cur_grid = best_grid
    cur_area = best_area

    for _attempt in range(2):
        nav_mask = cur_grid.depth_m >= 1.0
        if np.count_nonzero(nav_mask) < 25:
            nav_mask = cur_grid.depth_m >= MIN_WET_DEPTH_M
        if np.count_nonzero(nav_mask) < 10:
            break

        rc = np.argwhere(nav_mask)
        mean_r = float(np.mean(rc[:, 0]))
        mean_c = float(np.mean(rc[:, 1]))
        water_lat, water_lon = cur_grid.rc_to_lat_lon(mean_r, mean_c)

        cur_lat = 0.5 * (cur_area.min_lat + cur_area.max_lat)
        cur_lon = 0.5 * (cur_area.min_lon + cur_area.max_lon)

        # Shift past the partial water centroid (1.45x) so the full bay/channel slides into view
        dlat = (water_lat - cur_lat) * 1.45
        dlon = (water_lon - cur_lon) * 1.45
        if abs(dlat) < 0.002 and abs(dlon) < 0.002:
            break

        new_lat = max(orig_lat - max_dlat, min(orig_lat + max_dlat, cur_lat + dlat))
        new_lon = max(orig_lon - max_dlon, min(orig_lon + max_dlon, cur_lon + dlon))
        if abs(new_lat - cur_lat) < 0.001 and abs(new_lon - cur_lon) < 0.001:
            break

        cand_area = cur_area.model_copy(
            update={
                "min_lat": round(new_lat - half_lat, 6),
                "max_lat": round(new_lat + half_lat, 6),
                "min_lon": round(new_lon - half_lon, 6),
                "max_lon": round(new_lon + half_lon, 6),
            }
        )
        cand_grid = fetch_bathymetry_dem(
            cand_area.min_lon,
            cand_area.min_lat,
            cand_area.max_lon,
            cand_area.max_lat,
            target_max_px=target_max_px,
            cache_dir=cache_dir,
            http_client=http_client,
            as_of=as_of,
            warnings=warnings,
        )
        if cand_grid is None:
            break

        cand_frac = _wet_fraction(cand_grid)
        cur_grid = cand_grid
        cur_area = cand_area
        if cand_frac > best_frac + 0.03:
            best_frac = cand_frac
            best_grid = cand_grid
            best_area = cand_area
            if best_frac >= min_wet_fraction:
                break
        else:
            break

    return best_grid, best_area


def evaluate_race_window_currents(
    course_area: CourseAreaSpec,
    *,
    race_date_midnight: datetime,
    window_start_dt: datetime,
    window_end_dt: datetime,
    tide_series: TideForcingSeries | None,
    bay_series: BayCurrentForcingSeries | None,
    tide_station_id: str = "",
    bay_station_id: str = "",
    bay_station_lat_lon: tuple[float, float] | None = None,
    cache_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    as_of: datetime | None = None,
    target_max_px: int = 360,
    preloaded_grid: BathymetryGrid | None = None,
) -> ModelEvaluationResult | None:
    """Run the full 2D bathymetry current model across the race window and extract structured telemetry."""
    warnings: list[str] = list(course_area.warnings)
    eff_cache = cache_dir or DEFAULT_DEM_CACHE_DIR

    eff_area = course_area
    grid = preloaded_grid or fetch_bathymetry_dem(
        eff_area.min_lon,
        eff_area.min_lat,
        eff_area.max_lon,
        eff_area.max_lat,
        target_max_px=target_max_px,
        cache_dir=eff_cache,
        http_client=http_client,
        as_of=as_of,
        warnings=warnings,
    )
    if grid is None:
        return None

    # For mark-free venue_fallback domains, shift the frame over navigable water if >48% is dry land
    if preloaded_grid is None and eff_area.bbox_source == "venue_fallback":
        grid, eff_area = _recenter_fallback_bbox_over_water(
            eff_area,
            grid,
            target_max_px=target_max_px,
            cache_dir=eff_cache,
            http_client=http_client,
            as_of=as_of,
            warnings=warnings,
        )

    basis = solve_or_load_hydraulic_basis(
        grid,
        eff_area,
        bay_station_lat_lon=bay_station_lat_lon,
        cache_dir=eff_cache,
        http_client=http_client,
        as_of=as_of,
        warnings=warnings,
    )
    if basis.wet_cell_count < 25:
        warnings.append("Bathymetry DEM contained fewer than 25 connected wet cells; skipping modeled currents.")
        return None

    start_min = (window_start_dt - race_date_midnight).total_seconds() / 60.0
    end_min = (window_end_dt - race_date_midnight).total_seconds() / 60.0
    if end_min <= start_min:
        end_min = start_min + 240.0
    mid_min = 0.5 * (start_min + end_min)

    lag_max = float(course_area.deep_channel_lag_min)

    def _fmt_label(m: float) -> tuple[datetime, str]:
        dt = race_date_midnight + timedelta(minutes=m)
        tz_abbr = dt.tzname() or ""
        return dt, f"{dt.strftime('%H:%M')} {tz_abbr}".strip()

    # Evaluate hourly snapshot timestamps across [start_min, end_min] (capped at 10 maps)
    hourly_minutes: list[float] = []
    cur_h = start_min
    while cur_h <= end_min + 1e-6 and len(hourly_minutes) < 10:
        hourly_minutes.append(cur_h)
        cur_h += 60.0
    if hourly_minutes and (end_min - hourly_minutes[-1]) >= 20.0 and len(hourly_minutes) < 10:
        hourly_minutes.append(end_min)

    snapshots: list[EvaluatedSnapshotField] = []
    for m_val in hourly_minutes:
        dt, lbl = _fmt_label(m_val)
        slot_id = dt.strftime("%H%M")
        vx, vy = _evaluate_field_at_minute(basis, tide_series, bay_series, m_val, lag_max)
        spd_kts = (np.hypot(vx, vy) * KT_PER_MPS).astype(np.float32)
        tide_ft = round(tide_series.level_at(m_val) * FT_PER_M, 2) if tide_series is not None else None
        rate = tide_series.rate_at(m_val) if tide_series is not None else 0.0
        max_r = tide_series.max_rate_mps if tide_series is not None else 0.0
        bay_k = bay_series.signed_kts_at(m_val) if bay_series is not None else None
        stage_lbl, _ = _stage_label(rate, max_r, bay_k)
        trend = "rising" if rate > 1e-6 else ("falling" if rate < -1e-6 else "slack")
        snapshots.append(
            EvaluatedSnapshotField(
                slot=slot_id,
                timestamp_dt=dt,
                local_time_label=lbl,
                tide_height_ft=tide_ft,
                tide_rate_mps=rate,
                tide_trend=trend,
                stage_label=stage_lbl,
                vx_mps=vx,
                vy_mps=vy,
                speed_kts=spd_kts,
                spot_speeds_kts={},
            )
        )

    # Evaluate Start / Mid-Race / Finish fields for concise mark summary table columns
    summary_slots: list[tuple[Literal["start", "mid", "finish"], float, np.ndarray, np.ndarray]] = []
    for slot_name, m_val in (("start", start_min), ("mid", mid_min), ("finish", end_min)):
        # Reuse already-evaluated hourly snapshot if timestamp matches closely
        matched_snap = next(
            (s for s in snapshots if abs(((s.timestamp_dt - race_date_midnight).total_seconds() / 60.0) - m_val) < 1.0),
            None,
        )
        if matched_snap is not None:
            summary_slots.append((slot_name, m_val, matched_snap.vx_mps, matched_snap.vy_mps))
        else:
            svx, svy = _evaluate_field_at_minute(basis, tide_series, bay_series, m_val, lag_max)
            summary_slots.append((slot_name, m_val, svx, svy))

    # Evaluate 30-minute timeline steps across the race window for peaks, local slacks, and relief statistics
    step_minutes: list[float] = []
    cur_m = start_min
    while cur_m <= end_min + 1e-6:
        step_minutes.append(cur_m)
        cur_m += 30.0
    if not step_minutes or abs(step_minutes[-1] - end_min) > 5.0:
        step_minutes.append(end_min)

    step_fields: list[tuple[float, np.ndarray, np.ndarray]] = []
    for sm in step_minutes:
        svx, svy = _evaluate_field_at_minute(basis, tide_series, bay_series, sm, lag_max)
        step_fields.append((sm, svx, svy))

    # Build probe list: resolved course marks (up to 12) + auto Deep Channel / Shallow Relief probes if needed
    probes: list[CourseMarkLocation] = list(course_area.marks[:12])
    auto_zones = _auto_probe_zones(grid, basis.wet_mask)
    if len(probes) < 4:
        probes.extend(auto_zones)

    spot_currents: list[ModeledSpotCurrent] = []
    for probe in probes:
        cells, mean_depth_m = _sample_spot_neighborhood(grid, basis.wet_mask, probe.latitude, probe.longitude)
        if not cells:
            continue
        rows_idx = np.array([c[0] for c in cells])
        cols_idx = np.array([c[1] for c in cells])
        lag_min = round(depth_turn_lag_minutes(mean_depth_m, lag_max), 0)

        # Record exact local speed for each hourly snapshot chart
        spot_key = probe.mark_id or probe.name
        for snap in snapshots:
            h_vx = float(np.mean(snap.vx_mps[rows_idx, cols_idx]))
            h_vy = float(np.mean(snap.vy_mps[rows_idx, cols_idx]))
            snap.spot_speeds_kts[spot_key] = round(math.hypot(h_vx, h_vy) * KT_PER_MPS, 2)

        samples: list[ModeledVectorSample] = []
        for slot_name, m_val, s_vx, s_vy in summary_slots:
            s_dt, s_lbl = _fmt_label(m_val)
            mvx = float(np.mean(s_vx[rows_idx, cols_idx]))
            mvy = float(np.mean(s_vy[rows_idx, cols_idx]))
            spd_kts = round(math.hypot(mvx, mvy) * KT_PER_MPS, 2)
            set_deg = round((math.degrees(math.atan2(mvx, mvy))) % 360.0, 1) if spd_kts >= 0.02 else None
            set_card = _deg_to_cardinal(set_deg) if set_deg is not None else "Slack"
            # Local stage using lagged tide rate
            lag_t = m_val - lag_min
            lag_rate = tide_series.rate_at(lag_t) if tide_series is not None else 0.0
            max_r = tide_series.max_rate_mps if tide_series is not None else 0.0
            lag_bay = bay_series.signed_kts_at(lag_t) if bay_series is not None else None
            _, stg = _stage_label(lag_rate, max_r, lag_bay)
            if spd_kts < 0.03:
                stg = "slack"
            samples.append(
                ModeledVectorSample(
                    slot=slot_name,
                    timestamp=s_dt.isoformat(),
                    local_time_label=s_lbl,
                    speed_kts=spd_kts,
                    set_deg=set_deg,
                    set_cardinal=set_card,
                    stage=stg,
                )
            )

        # Peak and local slack across the 30-min steps
        peak_spd = -1.0
        peak_lbl = ""
        min_spd = 1e9
        min_lbl = ""
        for sm, svx, svy in step_fields:
            mvx = float(np.mean(svx[rows_idx, cols_idx]))
            mvy = float(np.mean(svy[rows_idx, cols_idx]))
            spd = math.hypot(mvx, mvy) * KT_PER_MPS
            _, slbl = _fmt_label(sm)
            if spd > peak_spd:
                peak_spd = spd
                peak_lbl = slbl
            if spd < min_spd:
                min_spd = spd
                min_lbl = slbl

        spot_currents.append(
            ModeledSpotCurrent(
                name=probe.name or f"Mark {probe.mark_id}",
                mark_id=probe.mark_id,
                latitude=probe.latitude,
                longitude=probe.longitude,
                depth_m=round(mean_depth_m, 1),
                depth_ft=round(mean_depth_m * FT_PER_M, 1),
                turn_lag_min=lag_min,
                samples=samples,
                peak_speed_kts=round(max(0.0, peak_spd), 2),
                peak_time_label=peak_lbl,
                local_slack_time_label=min_lbl if min_spd <= 0.12 else "",
            )
        )

    # Channel vs. shallow shoreline relief statistics across the dominant course hydraulic zone
    # (prevents Simpson's paradox when an estuary domain also includes faster open-bay border shoals).
    if basis.regime == "estuary_river":
        zone_mask = basis.wet_mask & (basis.bay_weight < 0.35)
        if np.count_nonzero(zone_mask) < 50:
            zone_mask = basis.wet_mask
    else:
        zone_mask = basis.wet_mask

    zone_depths = grid.depth_m[zone_mask]
    q75_depth = float(np.percentile(zone_depths, 75))
    deep_mask = zone_mask & (grid.depth_m >= q75_depth)
    shallow_mask = zone_mask & (grid.depth_m >= 0.5) & (grid.depth_m <= 2.5)
    if np.count_nonzero(shallow_mask) < 10:
        q25_depth = float(np.percentile(zone_depths, 25))
        shallow_mask = zone_mask & (grid.depth_m <= q25_depth)

    deep_speeds: list[float] = []
    shallow_speeds: list[float] = []
    for _, svx, svy in step_fields:
        spd_grid = np.hypot(svx, svy) * KT_PER_MPS
        if np.any(deep_mask):
            deep_speeds.append(float(np.mean(spd_grid[deep_mask])))
        if np.any(shallow_mask):
            shallow_speeds.append(float(np.mean(spd_grid[shallow_mask])))

    deep_mean = round(float(np.mean(deep_speeds)), 2) if deep_speeds else 0.0
    shallow_mean = round(float(np.mean(shallow_speeds)), 2) if shallow_speeds else 0.0
    relief_pct = round(max(0.0, (1.0 - shallow_mean / deep_mean) * 100.0), 0) if deep_mean > 0.02 else 0.0

    deep_med_h = float(np.median(grid.depth_m[deep_mask])) if np.any(deep_mask) else 6.0
    shallow_med_h = float(np.median(grid.depth_m[shallow_mask])) if np.any(shallow_mask) else 1.2
    lag_spread = round(
        max(0.0, depth_turn_lag_minutes(deep_med_h, lag_max) - depth_turn_lag_minutes(shallow_med_h, lag_max)),
        0,
    )

    summary = ModeledCurrentFieldSummary(
        dem_source=grid.dem_source,
        regime=basis.regime,
        area_name=course_area.area_name,
        bbox=(grid.min_lon, grid.min_lat, grid.max_lon, grid.max_lat),
        grid_resolution_m=round(0.5 * (grid.dx_m + grid.dy_m), 1),
        wet_cell_count=basis.wet_cell_count,
        tide_station_id=tide_station_id,
        bay_current_station_id=bay_station_id,
        upstream_area_km2=basis.upstream_area_km2,
        upstream_area_source=basis.upstream_area_source,
        deep_channel_lag_min=lag_max,
        shallow_mean_kts=shallow_mean,
        deep_channel_mean_kts=deep_mean,
        shoreline_relief_pct=relief_pct,
        turn_lag_spread_min=lag_spread,
        spot_currents=spot_currents,
        snapshot_images=[],
        warnings=warnings,
    )

    return ModelEvaluationResult(summary=summary, basis=basis, snapshots=snapshots, course_area=eff_area)
