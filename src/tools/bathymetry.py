"""NOAA NCEI bathymetry DEM retrieval, Float32 GeoTIFF decoding, and local disk caching."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import hashlib
import io
import json
import math
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image

HTTP_TIMEOUT_SECONDS = 10.0
DEM_CACHE_TTL_SECONDS = 30 * 24 * 3600  # 30 days
USER_AGENT = "agent-sailing-coach/1.0 (bathymetry-dem-fetcher)"

NOAA_DEM_ALL_URL = "https://gis.ngdc.noaa.gov/arcgis/rest/services/DEM_mosaics/DEM_all/ImageServer/exportImage"
NOAA_CRM_MOSAIC_URL = "https://gis.ngdc.noaa.gov/arcgis/rest/services/DEM_mosaics/CRM_mosaic/ImageServer/exportImage"

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DEM_CACHE_DIR = PROJECT_ROOT / ".cache" / "noaa_dem"


@dataclass
class BathymetryGrid:
    """Regular lat/lon bathymetry grid decoded from a NOAA NCEI Float32 GeoTIFF."""

    depth_m: np.ndarray  # shape (H, W), float32, >= 0 where water, 0 where land
    elev_m: np.ndarray  # shape (H, W), float32, negative = water, positive = land, NaN = missing
    min_lon: float
    min_lat: float
    max_lon: float
    max_lat: float
    dx_m: float
    dy_m: float
    dem_source: str = "NOAA NCEI DEM_all"
    cache_key: str = ""

    @property
    def height(self) -> int:
        return int(self.depth_m.shape[0])

    @property
    def width(self) -> int:
        return int(self.depth_m.shape[1])

    def lat_lon_to_rc(self, lat: float, lon: float) -> tuple[int, int]:
        """Convert (lat, lon) to nearest grid (row, col) where row 0 is max_lat and col 0 is min_lon."""
        h, w = self.depth_m.shape
        col_f = (lon - self.min_lon) / max(1e-9, (self.max_lon - self.min_lon)) * w - 0.5
        row_f = (self.max_lat - lat) / max(1e-9, (self.max_lat - self.min_lat)) * h - 0.5
        r = max(0, min(h - 1, int(round(row_f))))
        c = max(0, min(w - 1, int(round(col_f))))
        return r, c

    def rc_to_lat_lon(self, row: float, col: float) -> tuple[float, float]:
        """Convert grid cell center (row, col) to signed decimal (lat, lon)."""
        h, w = self.depth_m.shape
        lon = self.min_lon + ((col + 0.5) / w) * (self.max_lon - self.min_lon)
        lat = self.max_lat - ((row + 0.5) / h) * (self.max_lat - self.min_lat)
        return round(float(lat), 6), round(float(lon), 6)


def compute_dem_cache_key(
    min_lon: float,
    min_lat: float,
    max_lon: float,
    max_lat: float,
    target_max_px: int,
) -> str:
    raw = f"{min_lon:.5f},{min_lat:.5f},{max_lon:.5f},{max_lat:.5f}:{int(target_max_px)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def compute_grid_dimensions(
    min_lon: float,
    min_lat: float,
    max_lon: float,
    max_lat: float,
    target_max_px: int = 360,
) -> tuple[int, int, float, float]:
    """Compute aspect-ratio-preserving (cols, rows, dx_m, dy_m) for a lat/lon bounding box."""
    mid_lat = 0.5 * (min_lat + max_lat)
    cos_lat = max(0.2, math.cos(math.radians(mid_lat)))
    width_m = max(100.0, (max_lon - min_lon) * 111320.0 * cos_lat)
    height_m = max(100.0, (max_lat - min_lat) * 111132.0)

    if width_m >= height_m:
        cols = max(32, int(target_max_px))
        rows = max(32, int(round(cols * (height_m / width_m))))
    else:
        rows = max(32, int(target_max_px))
        cols = max(32, int(round(rows * (width_m / height_m))))

    dx_m = width_m / cols
    dy_m = height_m / rows
    return cols, rows, dx_m, dy_m


def decode_geotiff_elevation(raw_bytes: bytes) -> np.ndarray:
    """Decode a single-band Float32 (or numeric) TIFF payload into a 2D float32 numpy array."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        arr = np.asarray(img, dtype=np.float32)
    if arr.ndim == 3:
        arr = arr[:, :, 0]
    if arr.ndim != 2 or arr.size == 0:
        raise ValueError("Decoded DEM TIFF did not contain a valid 2D raster.")
    # Mask common GIS NoData sentinel values
    invalid = (~np.isfinite(arr)) | (arr <= -1e4) | (arr >= 1e4) | (np.isclose(arr, -9999.0))
    elev = arr.astype(np.float32, copy=True)
    elev[invalid] = np.nan
    return elev


def _load_cached_dem(
    cache_dir: Path,
    cache_key: str,
    now: datetime,
    refresh_cache: bool,
) -> tuple[BathymetryGrid | None, BathymetryGrid | None]:
    """Return (fresh_grid, stale_grid) from disk cache."""
    meta_path = cache_dir / f"dem_{cache_key}.json"
    npz_path = cache_dir / f"dem_{cache_key}.npz"
    if not (meta_path.exists() and npz_path.exists()):
        return None, None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        with np.load(npz_path) as npz:
            elev = npz["elev_m"].astype(np.float32)
            depth = npz["depth_m"].astype(np.float32)
        grid = BathymetryGrid(
            depth_m=depth,
            elev_m=elev,
            min_lon=float(meta["min_lon"]),
            min_lat=float(meta["min_lat"]),
            max_lon=float(meta["max_lon"]),
            max_lat=float(meta["max_lat"]),
            dx_m=float(meta["dx_m"]),
            dy_m=float(meta["dy_m"]),
            dem_source=str(meta.get("dem_source") or "NOAA NCEI DEM_all"),
            cache_key=cache_key,
        )
        if not refresh_cache and isinstance(meta.get("fetched_at"), str):
            fetched_dt = datetime.fromisoformat(meta["fetched_at"])
            if fetched_dt.tzinfo is None:
                fetched_dt = fetched_dt.replace(tzinfo=now.tzinfo)
            age_s = (now - fetched_dt.astimezone(now.tzinfo)).total_seconds()
            if 0 <= age_s <= DEM_CACHE_TTL_SECONDS:
                return grid, grid
        return None, grid
    except Exception:
        return None, None


def _save_cached_dem(cache_dir: Path, grid: BathymetryGrid, now: datetime) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    meta_path = cache_dir / f"dem_{grid.cache_key}.json"
    npz_path = cache_dir / f"dem_{grid.cache_key}.npz"
    meta = {
        "fetched_at": now.isoformat(),
        "min_lon": grid.min_lon,
        "min_lat": grid.min_lat,
        "max_lon": grid.max_lon,
        "max_lat": grid.max_lat,
        "dx_m": grid.dx_m,
        "dy_m": grid.dy_m,
        "dem_source": grid.dem_source,
        "shape": list(grid.depth_m.shape),
    }
    np.savez_compressed(npz_path, elev_m=grid.elev_m, depth_m=grid.depth_m)
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def fetch_bathymetry_dem(
    min_lon: float,
    min_lat: float,
    max_lon: float,
    max_lat: float,
    *,
    target_max_px: int = 360,
    cache_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    refresh_cache: bool = False,
    as_of: datetime | None = None,
    warnings: list[str] | None = None,
) -> BathymetryGrid | None:
    """Fetch a Float32 coastal bathymetry DEM from NOAA NCEI ImageServer with 30-day caching."""
    warn_list = warnings if warnings is not None else []
    now = as_of or datetime.now().astimezone()
    eff_cache = cache_dir or DEFAULT_DEM_CACHE_DIR
    cache_key = compute_dem_cache_key(min_lon, min_lat, max_lon, max_lat, target_max_px)

    fresh, stale = _load_cached_dem(eff_cache, cache_key, now, refresh_cache)
    if fresh is not None:
        return fresh

    cols, rows, dx_m, dy_m = compute_grid_dimensions(min_lon, min_lat, max_lon, max_lat, target_max_px)
    params = {
        "bbox": f"{min_lon},{min_lat},{max_lon},{max_lat}",
        "bboxSR": "4326",
        "imageSR": "4326",
        "size": f"{cols},{rows}",
        "format": "tiff",
        "pixelType": "F32",
        "interpolation": "RSP_BilinearInterpolation",
        "f": "image",
    }

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True)
    last_err = ""
    try:
        for url, source_label in (
            (NOAA_DEM_ALL_URL, "NOAA NCEI DEM_all"),
            (NOAA_CRM_MOSAIC_URL, "NOAA NCEI CRM_mosaic"),
        ):
            try:
                resp = client.get(url, params=params, headers={"User-Agent": USER_AGENT})
                resp.raise_for_status()
                ctype = (resp.headers.get("content-type") or "").lower()
                if "json" in ctype or "html" in ctype:
                    last_err = f"{source_label} returned non-TIFF response ({ctype})."
                    continue
                elev = decode_geotiff_elevation(resp.content)
                # Ensure valid submerged cells exist
                valid_water = np.isfinite(elev) & (elev < -0.1)
                if int(np.count_nonzero(valid_water)) < 25:
                    last_err = f"{source_label} returned too few valid water cells for bbox."
                    continue
                depth = np.where(np.isfinite(elev) & (elev < 0.0), -elev, 0.0).astype(np.float32)
                # Recompute exact dx_m/dy_m from actual returned raster dimensions
                act_rows, act_cols = depth.shape
                mid_lat = 0.5 * (min_lat + max_lat)
                cos_lat = max(0.2, math.cos(math.radians(mid_lat)))
                act_dx = max(1.0, (max_lon - min_lon) * 111320.0 * cos_lat / act_cols)
                act_dy = max(1.0, (max_lat - min_lat) * 111132.0 / act_rows)
                grid = BathymetryGrid(
                    depth_m=depth,
                    elev_m=elev,
                    min_lon=min_lon,
                    min_lat=min_lat,
                    max_lon=max_lon,
                    max_lat=max_lat,
                    dx_m=act_dx,
                    dy_m=act_dy,
                    dem_source=source_label,
                    cache_key=cache_key,
                )
                try:
                    _save_cached_dem(eff_cache, grid, now)
                except Exception:
                    pass
                return grid
            except Exception as exc:
                last_err = f"{source_label}: {exc}"
                continue

        if stale is not None:
            warn_list.append(f"NOAA NCEI DEM refresh failed ({last_err}); using stale local cache.")
            return stale
        warn_list.append(f"NOAA NCEI bathymetry DEM unavailable ({last_err}).")
        return None
    finally:
        if owns_client:
            client.close()


def estimate_upstream_basin_area_km2(
    inner_bbox: tuple[float, float, float, float],
    cut_lat: float,
    cut_lon: float,
    inward_lat_step: float,
    inward_lon_step: float,
    *,
    outer_radius_deg: float = 0.14,
    cache_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    as_of: datetime | None = None,
    warnings: list[str] | None = None,
) -> float | None:
    """Estimate upstream tidal basin area (km^2) behind an inland river cut via a coarse outer DEM flood-fill."""
    warn_list = warnings if warnings is not None else []
    min_lon_in, min_lat_in, max_lon_in, max_lat_in = inner_bbox

    outer_grid = fetch_bathymetry_dem(
        round(cut_lon - outer_radius_deg, 4),
        round(cut_lat - outer_radius_deg, 4),
        round(cut_lon + outer_radius_deg, 4),
        round(cut_lat + outer_radius_deg, 4),
        target_max_px=220,
        cache_dir=cache_dir,
        http_client=http_client,
        as_of=as_of,
        warnings=warn_list,
    )
    if outer_grid is None:
        return None

    h, w = outer_grid.depth_m.shape
    wet = outer_grid.depth_m >= 0.25

    # Mask out the entire inner high-res domain so flood-fill cannot wrap back into the open bay
    r_top, c_left = outer_grid.lat_lon_to_rc(max_lat_in, min_lon_in)
    r_bot, c_right = outer_grid.lat_lon_to_rc(min_lat_in, max_lon_in)
    r0, r1 = min(r_top, r_bot), max(r_top, r_bot)
    c0, c1 = min(c_left, c_right), max(c_left, c_right)

    blocked = np.zeros((h, w), dtype=bool)
    blocked[r0 : r1 + 1, c0 : c1 + 1] = True

    # Seed just outside the inner bbox along the inward direction from the upstream cut
    seed_lat = cut_lat + inward_lat_step
    seed_lon = cut_lon + inward_lon_step
    sr, sc = outer_grid.lat_lon_to_rc(seed_lat, seed_lon)

    # Search small neighborhood around seed for a wet unblocked cell
    start_rc: tuple[int, int] | None = None
    for rad in range(0, 6):
        for dr in range(-rad, rad + 1):
            for dc in range(-rad, rad + 1):
                nr, nc = sr + dr, sc + dc
                if 0 <= nr < h and 0 <= nc < w and wet[nr, nc] and not blocked[nr, nc]:
                    start_rc = (nr, nc)
                    break
            if start_rc is not None:
                break
        if start_rc is not None:
            break

    if start_rc is None:
        return None

    visited = np.zeros((h, w), dtype=bool)
    q: deque[tuple[int, int]] = deque([start_rc])
    visited[start_rc] = True
    count = 0
    edge_hits = 0

    while q:
        r, c = q.popleft()
        count += 1
        if r == 0 or r == h - 1 or c == 0 or c == w - 1:
            edge_hits += 1
        for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            nr, nc = r + dr, c + dc
            if 0 <= nr < h and 0 <= nc < w and not visited[nr, nc] and wet[nr, nc] and not blocked[nr, nc]:
                visited[nr, nc] = True
                q.append((nr, nc))

    # If the flood-fill immediately spilled into open ocean (> 25 outer-edge hits), this is not an enclosed upstream river
    if edge_hits > 25:
        return None

    cell_area_km2 = (outer_grid.dx_m * outer_grid.dy_m) / 1e6
    area_km2 = round(count * cell_area_km2, 2)
    if area_km2 < 0.3:
        return None
    return min(80.0, area_km2)
