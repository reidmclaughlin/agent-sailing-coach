# Feature Spec 009: Bathymetry-Driven Spatial Current Modeling (`009-bathymetry-current-modeling`)

## 1. Goal
Enhance `get_tidal_current_brief` (`src/tools/noaa_tides.py`) for **boat-specific briefings** by automatically deriving the regatta's racing area and mark positions from Sailing Instructions (plus NOAA ENC Direct Aids to Navigation), fetching NOAA NCEI coastal bathymetry DEMs, solving a 2D depth-conductance ($h^{5/3}$) sparse continuity/potential flow model with depth-dependent turn lag, and surfacing:
1. Deterministic per-mark and channel-vs-shoreline current telemetry inside `TidalCurrentBriefing` for Gemini Stage 2 tactical synthesis under a new `bathymetry_modeled_current` weighting mode.
2. Three static race-window PNG current maps (`Start`, `Mid-Race`, `Finish`) displayed **exclusively on the detailed `Tides & Currents Details` HTML page** (and Markdown/exported boat bundles), while keeping the main briefing page (`briefing.html.j2`) concise with a race-day current summary and link to the detail page.

**Boat-Specific Gating Rule:**
- When a briefing targets a specific boat (`boat_name` / `boat_name_focus` configured), the bathymetry current modeling pipeline runs automatically.
- When a generic regatta briefing is generated without a specific boat, it strictly falls back to the existing NOAA station-only behavior (`current_and_tide` / `tide_primary_current_summary`) with zero DEM or ENC API calls.

---

## 2. External APIs & Local Caching

All external HTTP calls use `httpx.Client` with a strict `10.0` second timeout and 30-day local disk caches under `.cache/` (with stale-cache fallback on network failure).

### 2.1 NOAA ENC Direct to GIS (Government Marks / ATONs)
- **Endpoints:**
  - `https://gis.charttools.noaa.gov/arcgis/rest/services/encdirect/enc_harbour/MapServer` (primary)
  - `https://gis.charttools.noaa.gov/arcgis/rest/services/encdirect/enc_approach/MapServer` (fallback)
- **Operation:** Discover lateral/special/safe-water buoy & beacon sub-layer IDs from the MapServer directory JSON, then issue spatial envelope queries (`geometry=min_lon,min_lat,max_lon,max_lat`, `geometryType=esriGeometryEnvelope`, `inSR=4326`, `outSR=4326`, `f=json`) around the geocoded venue (`±0.08°`).
- **Cache:** `.cache/noaa_enc/` (30-day TTL).

### 2.2 NOAA NCEI Bathymetry DEM Mosaic
- **Primary Endpoint:** `https://gis.ngdc.noaa.gov/arcgis/rest/services/DEM_mosaics/DEM_all/ImageServer/exportImage`
- **Fallback Endpoint:** `https://gis.ngdc.noaa.gov/arcgis/rest/services/DEM_mosaics/CRM_mosaic/ImageServer/exportImage`
- **Parameters:** `bbox=min_lon,min_lat,max_lon,max_lat`, `bboxSR=4326`, `imageSR=4326`, `size=cols,rows`, `format=tiff`, `pixelType=F32`, `f=image`.
- **Decoding:** Pure Python via `Pillow` (`PIL.Image`) + `numpy` (`float32`), converting negative elevations to positive water depth (`depth_m = max(0, -elev_m)`).
- **Cache:** `.cache/noaa_dem/<bbox_hash>.npz` + `.json` (raw DEM) and `.cache/noaa_dem/<bbox_hash>_basis.npz` (solved linear PDE basis fields), 30-day TTL.

### 2.3 NOAA CO-OPS 6-Minute Tide & 3-Day Current Forcing
- **6-Minute Tides:** `product=predictions`, `datum=MLLW`, `interval=6`, `units=metric`, `time_zone=lst_ldt`, `begin_date=D-1`, `end_date=D+1`.
- **3-Day Current Turns:** `product=currents_predictions`, `interval=max_slack`, `units=english`, `time_zone=lst_ldt`, `begin_date=D-1`, `end_date=D+1`.

---

## 3. Mathematical Model (`src/tools/current_model.py`)

1. **Connected Wet Grid:** Wet cells defined as `depth_m >= 0.3 m`; keep the largest connected component nearest the course centroid/marks.
2. **Boundary Classification:** Partition outer-edge wet segments into the open-bay / seaward Dirichlet boundary (`phi = 0`) and an optional narrow inland upstream river cut (if present). When an upstream cut exists and no manual `upstream_area_km2` override is provided, estimate $A_{\text{up}}$ via a single coarse (~150 m/px) outer DEM flood-fill behind the cut.
3. **Linear Sparse Conductance PDE (`scipy.sparse.linalg.spsolve`):**
   - Face conductance between adjacent wet cells: $C_{ij} = \bar{h}_{ij}^{5/3}$.
   - **Local tidal-prism basis** ($\mathbf{u}_{\text{local}}$): $\nabla \cdot (h^{5/3}\nabla\phi_1) = 1$, scaled by tide rate $\dot{\eta}(t) = (\eta(t+24\text{m}) - \eta(t-24\text{m})) / 2880\text{ s}$.
   - **Upstream tidal-prism basis** ($\mathbf{u}_{\text{up}}$): $\nabla \cdot (h^{5/3}\nabla\phi_2) = 0$ with unit flux distributed $\propto h^{5/3}$ along the upstream cut, scaled by $A_{\text{up}} \cdot \dot{\eta}(t)$.
   - **Bathymetry-steered regional flow bases** ($\mathbf{u}_{\text{reg},E}, \mathbf{u}_{\text{reg},N}$): $\nabla \cdot (h^{5/3}\nabla\phi) = 0$ driven by unit open-boundary potentials, blended using smooth graph distance weight $w(\mathbf{x}) \in [0, 1]$ from the open-bay boundary and shallow friction attenuation $(h/h_{\text{ref}})^{2/3}$.
4. **Depth-Dependent Turn Lag:**
   $$\tau(h) = \tau_{\max} \cdot \min\left(1,\; \frac{\arctan(0.12\,h)}{\arctan(0.12 \times 12)}\right)$$
   with default $\tau_{\max} = 60\text{ min}$ (quantized to 5-minute forcing bins), reflecting earlier current reversal in shallow water and momentum lag in deep channels.

---

## 4. Course Area & Multi-Course / Multi-Circle Resolution (`src/tools/course_area.py`)
- Load optional `regattas/<slug>/course_area_config.json` overrides (`bbox`, `marks`, `upstream_area_km2`, `deep_channel_lag_min`, optional per-class entries).
- Scan SI / Amendment / course documents (falling back to NOR) for:
  - Explicit DMS / DDM / decimal coordinates via `extract_coordinates_from_text`.
  - Named USCG/NOAA government marks matched against NOAA ENC Direct ATON features.
  - Relative drop-mark offsets (e.g., `0.3 nm West of Fl Red "4"`, `0.1 nm SE of Naval Academy Bridge`).
- **Multi-course union:** For contiguous multi-course events (e.g., AYC Frostbite Courses A–L), compute one union bounding box covering all candidate marks.
- **Multi-circle class focus:** When SIs separate circles by class and `boat_class_focus` is provided, prioritize marks/circles matching `boat_class_focus`.
- Save resolved geometry to `regattas/<slug>/course_area_resolved.json`.

---

## 5. Outputs, Rendering & Boat Site Export
- **Pydantic Models (`src/models/briefing.py`):** `CourseMarkLocation`, `CourseAreaSpec`, `ModeledVectorSample`, `ModeledSpotCurrent`, `ModeledCurrentSnapshotRef`, `ModeledCurrentFieldSummary`, plus `TidalCurrentBriefing.tactical_weighting` adding `"bathymetry_modeled_current"` and `TidalCurrentBriefing.modeled_currents`.
- **Static PNG Snapshots (`src/render/current_map_renderer.py`):** 3 Pillow-rendered maps (`Start`, `Mid-Race`, `Finish`) saved under `regattas/<slug>/images/currents_{race_date}_{area_hash}_{slot}.png`.
- **Main Briefing Page (`briefing.html.j2`):** NO current map images; displays concise race-day current summary metrics (channel vs. shallow relief, turn lag, model-estimate badge/note), the 4-section Tactical Tide & Current Brief narrative, and a link to `Tides & Currents Details`.
- **Detailed Tides & Currents Page (`tides_currents.html.j2`):** Displays the 3 current map snapshots, the Modeled Currents at Course Marks & Zones table, and Hydraulic Model Parameters alongside NOAA tables.
- **Boat Site Export (`src/export_boat_site.py`):** `_copy_referenced_assets` copies all referenced `modeled_currents.snapshot_images` into the isolated boat bundle.

---

## 6. Acceptance Criteria
- [ ] Boat-specific briefings (`boat_name` set) resolve course area, run the 2D bathymetry solver, generate 3 PNG snapshots, and activate `bathymetry_modeled_current` when no NOAA station is `<= 0.25 nm`.
- [ ] Generic briefings (no `boat_name`) strictly fall back to the existing NOAA station-only behavior with zero DEM/ENC calls.
- [ ] All timestamps remain ISO-8601 with explicit local timezone offsets; all coordinates are normalized signed decimal degrees.
- [ ] DEM, ENC, or solver failures degrade cleanly to `tide_primary_current_summary` with explicit warnings without crashing the agent.
- [ ] Main briefing HTML contains race-day current summary only (no current map images); detailed `*_tides_currents.html` hosts the 3 maps and mark table; `export_boat_site.py` copies all snapshot images.
- [ ] Offline `pytest` suite (`tests/test_bathymetry_currents.py`) and existing tests pass, plus live Annapolis / AYC Frostbite smoke validation against `working/severn_current_viewer.html`.
