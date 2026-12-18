# Course Area & Marks Configuration Guide (`course_area_config.json`)

When generating a **boat-specific** `pre_day` briefing (`--boat-name "..."`), `agent-sailing-coach` automatically determines the racing area bounding box and course marks from the regatta's Sailing Instructions and NOAA ENC Direct, then runs the 2D bathymetry current model.

Whenever you want to **shift the map frame** (e.g., show more water to the north, trim excess land, or zoom in on a specific starting area), **add/pin drop marks**, or **tune hydraulic parameters**, you can drop a `course_area_config.json` file into that regatta's folder.

---

## 1. Where the File Lives

Each regatta folder under `regattas/<regatta_slug>/` supports two course-area JSON files:

| File | Managed By | Purpose |
| --- | --- | --- |
| `course_area_resolved.json` | Auto-generated on each boat briefing run | Read-only snapshot of what the resolver actually used (`bbox`, resolved marks, source). Great starting template! |
| `course_area_config.json` | **You (manual override)** | Overrides any fields you specify (`bbox`, `marks`, `area_name`, `upstream_area_km2`, `deep_channel_lag_min`, per-class `classes`). Never overwritten by the agent. |

Example path:
```text
regattas/2027-viper-winter-series-1_2027_Viper_Winter_Series_1/course_area_config.json
```

> **Tip:** You only need to include the fields you want to override. Any omitted field continues to be resolved automatically.

---

## 2. Supported Fields Reference

| Field | Type | Default / Behavior | Description |
| --- | --- | --- | --- |
| `area_name` | `string` | Regatta name | Short title displayed on the Tides & Currents page header. |
| `bbox` | `[min_lon, min_lat, max_lon, max_lat]` | Auto from SI marks or water-centered fallback | Exact map & DEM bounding box in **signed decimal degrees (WGS84)**. Setting `bbox` disables automatic water-seeking re-centering. |
| `marks` | `list[object]` | Auto from SI coords + NOAA ENC | Explicit list of marks (`mark_id`, `name`, `latitude`, `longitude`). Takes precedence over auto-resolved marks with the same `mark_id`. |
| `upstream_area_km2` | `number` | Auto coarse DEM flood-fill (for cut rivers) | Upstream tidal basin area in $\text{km}^2$ behind a cut river boundary (e.g., `20.0` for Severn River; `0.0` for open bays). |
| `deep_channel_lag_min` | `number` (`0`–`120`) | `60.0` | Maximum deep-channel current turn lag in minutes (saturating near 12 m depth). |
| `classes` | `object` | *(optional)* | Per-class override blocks keyed by boat class name (e.g., `"J/105"`, `"Viper 640"`) for multi-circle regattas. |

---

## 3. Adjusting the Map Area (`bbox`)

`bbox` is a 4-number array in **West, South, East, North** order:

```json
"bbox": [min_lon, min_lat, max_lon, max_lat]
```

### Quick Direction Cheat Sheet (North America / Western Hemisphere)
Remember that West longitudes are **negative** (e.g., `-82.615` is **west** of `-82.545`).

| Goal | Which Value to Change | How to Change It |
| --- | --- | --- |
| **More water to the North** | `max_lat` (4th number) | **Increase** (e.g., `27.353` → `27.390`) |
| **Trim water/land on the South** | `min_lat` (2nd number) | **Increase** (e.g., `27.303` → `27.325`) |
| **More water to the South** | `min_lat` (2nd number) | **Decrease** (e.g., `27.325` → `27.295`) |
| **More water to the West** | `min_lon` (1st number) | **More negative** (e.g., `-82.589` → `-82.615`) |
| **Trim land on the East** | `max_lon` (3rd number) | **More negative** (e.g., `-82.532` → `-82.545`) |
| **More water to the East** | `max_lon` (3rd number) | **Less negative** (e.g., `-76.450` → `-76.430`) |

### Distance Rules of Thumb
- **Latitude:** `0.01°` ≈ **`0.60 nm`** (`1.11 km`), `0.05°` ≈ **`3.0 nm`**.
- **Longitude:** `0.01°` ≈ `0.60 × cos(lat)` nm (~`0.53 nm` in Florida, ~`0.47 nm` in Chesapeake Bay, ~`0.45 nm` in New England).
- **Recommended span:** Keep the box roughly **`2 nm` to `5 nm`** on a side so the NOAA NCEI bathymetry grid stays sharp (~`10–25 m` per cell).

### Easy Ways to Pick Coordinates
1. **Start from the existing frame:** Open `regattas/<slug>/course_area_resolved.json`, copy its `min_lon`, `min_lat`, `max_lon`, `max_lat`, and nudge the edges using the table above.
2. **Use Google Maps / Chartplotter:** Right-click the **Southwest corner** and **Northeast corner** of your desired sailing area in Google Maps (Google shows `lat, lon` — remember to swap to `[lon, lat]` in `bbox`!).

---

## 4. Adding or Overriding Course Marks (`marks`)

Every entry in `"marks"` is plotted on every hourly current map **and** automatically gets a dedicated row in the **Modeled Currents at Course Marks & Zones** table (depth, Start/Mid/Finish speeds & sets, peak speed, and turn lag).

### Mark Object Schema
```json
{
  "mark_id": "W1",
  "name": "Mark W1 (Orange Inflatable Windward)",
  "latitude": 27.3725,
  "longitude": -82.5780
}
```

- **`mark_id`**: Short label shown in the chart badge (`W1`, `L1`, `Start`, `13`, `X1`). Numeric IDs like `"13"` render as `M13` on the map.
- **`name`**: Descriptive label shown in the mark table—and used to pick the **chart symbol color & shape**:

| Keywords in `name` or `mark_id` | Chart Symbol |
| --- | --- |
| `"Inflatable"`, `"Drop"`, `"Dropmark"`, `"MarkSetBot"`, or `mark_id` starting with `X` | Orange Diamond |
| `"Green"` (e.g., `Green Can "13"`) | Green Square |
| `"Red"` or `"Nun"` (e.g., `Red Nun "14"`) | Red Triangle |
| `"Yellow"` (e.g., `Yellow Can "A"`) | Yellow Circle |
| Anything else (e.g., `"Start"`, `"Lighted Buoy"`, `"Pin"`) | Teal Circle |

- **Precedence:** If a `mark_id` in `course_area_config.json` matches a mark auto-resolved from SIs/NOAA ENC (for example, `"X2"`), your coordinates replace the auto-resolved position. Other SI marks continue to resolve normally unless you omit SI docs.

### Converting Sailing Instruction Coordinates to Signed Decimal Degrees
If your SIs list coordinates in **Degrees Decimal Minutes (DDM)** such as `27° 22.35' N, 82° 34.68' W`:
- `latitude = degrees + minutes / 60` → `27 + 22.35 / 60 = 27.3725` (negative if `S`)
- `longitude = -(degrees + minutes / 60)` → `-(82 + 34.68 / 60) = -82.5780` (negative for `W`, positive for `E`)

---

## 5. Tuning Hydraulic Parameters (Optional)

- **`upstream_area_km2`**:
  - Use this when a river or estuary extends beyond the top/side edge of your bounding box (e.g., Upper Severn River above the Naval Academy Bridge). Larger values increase river current speeds proportionally; `0.0` turns off upstream river inflow (appropriate for open bays or lakes).
  - Check what the auto-estimator picked in the *Model parameters* footer on `*_tides_currents.html` (e.g., `Upstream tidal area: 11.2 km² (auto_coarse_dem)`), then adjust if local knowledge indicates stronger/weaker river flow.
- **`deep_channel_lag_min`**:
  - Controls how many minutes later deep water (`>= 12 m`) turns compared to shallow shorelines (default `60.0` min). Lower it (e.g., `30.0`) for shallow uniform bays where currents turn almost simultaneously; increase it (up to `120.0`) for deep ship channels with strong momentum.

---

## 6. Multi-Circle Regattas (Per-Class Overrides)

For events like NOODs where different fleets sail on separate racing circles miles apart, add a `"classes"` block. The agent automatically matches the boat's configured `boat_class` (ignoring punctuation/case, so `"J/105"` matches `"J105"`):

```json
{
  "area_name": "Annapolis NOOD — Default",
  "bbox": [-76.47, 38.90, -76.38, 38.98],
  "classes": {
    "J/105": {
      "area_name": "Circle Alpha (J/105)",
      "bbox": [-76.45, 38.91, -76.38, 38.97],
      "upstream_area_km2": 0.0,
      "marks": [
        { "mark_id": "RC", "name": "Circle Alpha RC Signal", "latitude": 38.9400, "longitude": -76.4150 },
        { "mark_id": "W", "name": "Inflatable Windward", "latitude": 38.9520, "longitude": -76.4120 }
      ]
    },
    "Viper 640": {
      "area_name": "Circle Bravo (Viper 640)",
      "bbox": [-76.48, 38.94, -76.42, 38.99]
    }
  }
}
```

---

## 7. Complete Examples

### Example A — Sarasota Bay (Shifted North of New Pass + Drop Marks)
Save to `regattas/2027-viper-winter-series-1_2027_Viper_Winter_Series_1/course_area_config.json`:

```json
{
  "area_name": "Sarasota Bay (North of New Pass)",
  "bbox": [-82.615, 27.325, -82.545, 27.390],
  "deep_channel_lag_min": 45.0,
  "marks": [
    {
      "mark_id": "RC",
      "name": "Approximate Starting Area (North of New Pass)",
      "latitude": 27.3520,
      "longitude": -82.5780
    },
    {
      "mark_id": "W1",
      "name": "Inflatable Windward Zone (North Bay)",
      "latitude": 27.3680,
      "longitude": -82.5820
    },
    {
      "mark_id": "NP",
      "name": "New Pass Channel Entrance",
      "latitude": 27.3345,
      "longitude": -82.5830
    }
  ]
}
```

### Example B — AYC Frostbite (Keep Auto ENC Marks, Tune River Area & Pin Drop Marks)
Save to `regattas/50577_20262027_AYC_Frostbite_Series_1/course_area_config.json`:

```json
{
  "area_name": "Lower Severn River & Annapolis Harbor",
  "upstream_area_km2": 20.0,
  "deep_channel_lag_min": 60.0,
  "marks": [
    {
      "mark_id": "X1",
      "name": "Mark X1 (Inflatable 0.1 nm SE of Bridge)",
      "latitude": 38.9910,
      "longitude": -76.4845
    }
  ]
}
```
*(Because `bbox` is omitted here, the bounding box still auto-fits around all 10 marks from SI Attachment B + NOAA ENC while overriding `X1` and `upstream_area_km2`.)*

---

## 8. Applying and Verifying Your Changes

1. **Save `course_area_config.json`** in the regatta directory.
2. **Re-run the boat briefing** (no need to clear `.cache/`—the model hashes `bbox`, `upstream_area_km2`, and `deep_channel_lag_min` automatically, so any edit triggers a fresh DEM fetch, PDE basis solve, and new hourly PNG maps):
   ```bash
   .venv/bin/python src/morning_briefing.py \
     --input regattas.csv \
     --regatta-id 2027-viper-winter-series-1 \
     --boat-name "USA 258" \
     --phase pre_day
   ```
3. **Verify the result:**
   - Check `regattas/<slug>/course_area_resolved.json` — `"bbox_source"` should read `"config_override"` and your marks should show `"source": "config_override"`.
   - Open `regattas/<slug>/briefings/<boat_slug>/day_XX_*_tides_currents.html` to inspect the updated hourly 2-column current maps and mark table.
   - If publishing to Cloudflare Pages, re-run `.venv/bin/python src/export_boat_site.py --boat-name "USA 258"` so the new PNGs are copied into `dist/`.
