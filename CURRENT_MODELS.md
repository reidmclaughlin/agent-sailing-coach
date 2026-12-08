# Tidal Current Models — Agent Sailing Coach

This document describes the tidal current models, real-time observation layers, and prototype tools available in `agent-sailing-coach`, how each model works, when it is selected, and its strengths and limitations.

---

## Model Selection Overview

For every regatta briefing with a known target race date, `get_tidal_current_brief` (`src/tools/noaa_tides.py`) discovers the nearest NOAA CO-OPS tide station, the 2 nearest NOAA current prediction stations, and (on race day) the nearest live NOAA PORTS meter. Depending on **station proximity** and whether the briefing is **boat-specific** or **generic**, the system selects one of three tactical weighting modes—plus an optional live nowcast overlay:

```mermaid
flowchart TD
    START["Briefing Request + Resolved Venue Coordinates"] --> ST["Query NOAA CO-OPS Stations\n(nearest tide, 2 nearest current predictions, live PORTS <= 15 nm)"]
    ST --> BOAT{"Boat-specific briefing?\n(boat_name configured)"}
    BOAT -- "No (Generic briefing)" --> PROX_G{"NOAA current station\n<= 0.25 nm?"}
    PROX_G -- "Yes" --> M1["Model 1: Local Current + Tide\n(current_and_tide)"]
    PROX_G -- "No" --> M2["Model 2: Tide-Primary\n(tide_primary_current_summary)"]

    BOAT -- "Yes (Boat briefing)" --> BATH["Run 2D Bathymetry Current Model\n(SI marks + NOAA ENC + NCEI DEM + h^(5/3) solver)"]
    BATH --> PROX_B{"NOAA current station\n<= 0.25 nm?"}
    PROX_B -- "Yes" --> M1B["Model 1: Local Current + Tide\n(+ modeled hourly maps & mark table as spatial context)"]
    PROX_B -- "No" --> OK{"Bathymetry model\nsucceeded?"}
    OK -- "Yes" --> M3["Model 3: Bathymetry-Modeled Current\n(bathymetry_modeled_current)"]
    OK -- "No (offline / non-US / DEM error)" --> M2

    M1 & M1B & M2 & M3 --> LIVE{"Live PORTS meter <= 15 nm\nAND race_date == today?"}
    LIVE -- "Yes" --> PORTS["Attach Live PORTS Nowcast\n(Anomaly Check overlay)"]
    LIVE -- "No" --> OUT["Render Briefing + Tides & Currents Page"]
    PORTS --> OUT
```

### Quick Comparison

| Model / Mode | `tactical_weighting` Value | When Selected | Spatial Resolution | Validated? | Visual Maps |
| --- | --- | --- | --- | --- | --- |
| **1. NOAA Direct Local Station** | `current_and_tide` | NOAA current station `<= 0.25 nm` from course | Single point (station bin) | Yes (NOAA harmonic station) | Bonus hourly maps on boat briefings |
| **2. Tide-Primary + Regional Summary** | `tide_primary_current_summary` | No station `<= 0.25 nm` AND generic briefing (or DEM unavailable) | Tide gauge + distant regional ref | Yes (tides); distant ref only | None (tables only) |
| **3. 2D Bathymetry Hydraulic Model** *(Estuary/River & Open-Bay sub-regimes)* | `bathymetry_modeled_current` | Boat briefing (`boat_name` set) AND no station `<= 0.25 nm` AND US coastal DEM available | ~10–30 m 2D grid across racing area | **No** (unvalidated model estimate) | Hourly PNGs in 2-col grid on Detail page |
| **4. Live NOAA PORTS Nowcast** *(Overlay)* | *(attaches `live_nowcast`)* | PORTS meter `<= 15 nm` AND `race_date == today` | Single real-time ADCP meter | Yes (live measurement) | Callout card + Anomaly Check |
| **5. Standalone Severn Viewer** *(Prototype)* | *(standalone HTML)* | Opened manually in browser (`working/severn_current_viewer.html`) | ~10.8 m grid (Lower Severn only) | **No** (unvalidated model estimate) | Interactive HTML Canvas + time scrubber |

---

## Model 1: NOAA CO-OPS Direct Local Current Station (`current_and_tide`)

**Implementation:** `src/tools/noaa_tides.py` (`get_tidal_current_brief`)

### How It Works
- Ranks all NOAA CO-OPS `currentpredictions` stations by Haversine distance (nautical miles) from the resolved course coordinates, deduplicating multi-bin stations to the shallowest/surface current bin.
- When at least one station lies within **`0.25 nm`** of the course, it treats that station's harmonic predictions as directly representative of on-course current alongside the nearest NOAA `tidepredictions` station (MLLW High/Low).
- Handles NOAA's two harmonic station classes strictly:
  - **Reference (`"R"`) stations**: Fetches both `interval=max_slack` (Max Flood, Max Ebb, Slack turns) and `interval=h` (hourly speed & set °T curve filtered to the race window).
  - **Subordinate (`"S"`) stations**: Fetches `interval=max_slack` only (never queries `interval=h`, which NOAA rejects on subordinate stations).
- Station catalogs (`tidepredictions`, `currentpredictions`, `currents`) are cached locally under `.cache/noaa_stations/` with a 30-day TTL and stale-cache fallback on network error.

### Strengths & Limitations
- **Strengths**: Official harmonic predictions anchored to historical ADCP deployments; fast, zero geospatial computation.
- **Limitations**: Point-only data—does not capture spatial gradients across the race course (shoreline relief vs. channel acceleration) unless paired with the bathymetry model on boat briefings. Many harbors, creeks, and inshore courses have no NOAA station within `0.25 nm`.

---

## Model 2: Tide-Primary with Distant Regional Current Summary (`tide_primary_current_summary`)

**Implementation:** `src/tools/noaa_tides.py`, `src/agent/briefing_agent.py`

### How It Works
- Activated whenever all NOAA current prediction stations are farther than **`0.25 nm`** from the course **and** either:
  - The briefing is a **generic regatta briefing** (no `boat_name` configured), or
  - The 2D bathymetry model could not run (non-US venue, offline without cached DEM, or NOAA DEM error).
- Uses the nearest NOAA tide station (High/Low MLLW times and heights) as the primary tactical input, and includes up to 2 distant NOAA current stations explicitly flagged as `Distant Reference` (`is_local_to_course = False`).
- Instructs Gemini's Stage 2 tactical synthesizer to weight guidance toward tidal stage (rising vs. falling water, shoal clearance, turn timing), treat distant current speeds only as approximate regional context (always citing distance in nm), and explicitly advise an on-water pre-start drift check.

### Strengths & Limitations
- **Strengths**: Conservative and transparent—never fabricates false precision from a current station miles away; works cleanly for generic briefings and degrades safely when external DEM services are unavailable.
- **Limitations**: Provides no localized speed, set direction, or channel-vs-shoreline relief numbers on the actual race course.

---

## Model 3: 2D Bathymetry Hydraulic Current Model (`bathymetry_modeled_current`)

**Implementation:**
- Course area & ENC mark resolver: `src/tools/course_area.py`
- Bathymetry DEM fetcher & upstream basin estimator: `src/tools/bathymetry.py`
- 2D sparse hydraulic PDE solver & evaluator: `src/tools/current_model.py`
- Static hourly PNG map renderer: `src/render/current_map_renderer.py`

**Gating:** Runs **only for boat-specific briefings** (`boat_name` configured). Generic regatta briefings skip this model entirely and fall back to Models 1/2.

### Step 1 — Course Area & Mark Resolution
1. Parses Sailing Instructions (prioritizing `SI` / `AMENDMENT` / course attachments over `NOR`) to extract explicit DMS/DDM/decimal coordinates, named USCG/NOAA government marks (e.g., `Green Can "1SC"`, `Annapolis Harbor Channel Lighted Buoy "9"`), and relative drop-mark offsets (e.g., `0.1 nm SE of Naval Academy Bridge`, `0.3 nm West of Fl Red "4"`).
2. Resolves named government marks against **NOAA ENC Direct to GIS** (`enc_harbour` / `enc_approach` ArcGIS REST MapServers, cached 30 days under `.cache/noaa_enc/`), scoring S-57 `OBJNAM`, `COLOUR`, `BOYSHP`, lighted-aid hints, and channel keywords.
3. Computes one union bounding box covering all marks for contiguous multi-course events (such as AYC Frostbite Courses A–L), supports `boat_class_focus` filtering for multi-circle events, and writes `regattas/<slug>/course_area_resolved.json`. Optional manual overrides can be placed in `regattas/<slug>/course_area_config.json`.

### Step 2 — Coastal Bathymetry DEM
- Fetches a Float32 GeoTIFF elevation raster for the resolved bounding box from **NOAA NCEI `DEM_mosaics/DEM_all/ImageServer`** (fallback: `CRM_mosaic`), targeting ~10–30 m grid resolution (`<= 360 px` on the longest axis).
- Decodes directly with Pillow + NumPy (no GDAL/rasterio dependency), converts negative elevations to positive water depths (`depth_m`), masks NoData sentinels, and caches under `.cache/noaa_dem/` (30-day TTL).

### Step 3 — Sparse 2D $h^{5/3}$ Conductance Solver & Sub-Regimes
On the connected wet grid (`depth_m >= 0.3 m`), the solver partitions outer-edge wet segments into the **open-bay boundary** (widest mouth / closest to the NOAA Bay current station) and any distinct narrow **inland upstream river cut**. Using `scipy.sparse.linalg.spsolve`, it solves four linear elliptic PDE bases with Manning-like hydraulic face conductance $G_{ij} \propto \bar{h}_{ij}^{5/3}$ and caches the solved basis once per regatta area (`basis_*.npz`):

1. **Local tidal-prism basis ($\mathbf{u}_{\text{local}}$)**: $\nabla \cdot (h^{5/3}\nabla \phi_1) = -A_{\text{cell}}$ inside the domain, $\phi_1 = 0$ on the open-bay boundary. Captures water flowing in and out to raise/lower the local harbor, creeks, and coves.
2. **Upstream estuary tidal-prism basis ($\mathbf{u}_{\text{up}}$)**: $\nabla \cdot (h^{5/3}\nabla \phi_2) = 0$ inside, with unit flux ($1\text{ km}^2$) distributed $\propto h^{5/3}$ across any upstream river cut, $\phi_2 = 0$ on the open-bay boundary.
3. **Bathymetry-steered regional flow bases ($\mathbf{u}_{\text{reg},E}, \mathbf{u}_{\text{reg},N}$)**: $\nabla \cdot (h^{5/3}\nabla \phi) = 0$ driven by unit East/North boundary potentials on the open-bay boundary, normalized to `1.0×` median speed in deep open water so flow naturally accelerates in deep channels, slows over shoals ($\propto h^{2/3}$), and steers around headlands.

From the boundary geometry, the solver automatically selects one of **two hydraulic sub-regimes**:

#### Sub-Regime 3a: Estuary / River (`estuary_river`)
- **Typical venues**: Rivers, harbors, creeks, and single-mouth estuaries (e.g., Lower Severn River & Annapolis Harbor, Charleston Harbor, Newport Harbor).
- **Physics**: Combines local + upstream tidal-prism flow inside the river/harbor, transitioning smoothly via graph distance (`bay_weight` $w \in [0, 1]$) into the regional NOAA Bay current outside the mouth.
- **Upstream basin area ($A_{\text{up}}$)**: When a narrow inland river cut exists and no config override is set, a single coarse outer DEM (~150 m/px) flood-fills connected inland water behind the cut to estimate $A_{\text{up}}$ automatically (for example, `~11.2 km²` for the upper Severn River above Naval Academy Bridge).

#### Sub-Regime 3b: Open Bay / Sound Blended (`open_bay_blended`)
- **Typical venues**: Open bays, sounds, and coastal windward/leeward circles without a single narrow upstream river cut (e.g., Sarasota Bay, Long Island Sound, Buzzards Bay, open Chesapeake Bay).
- **Physics**: Regional bathymetry-steered through-flow dominates across open water ($w \approx 0.7\text{–}1.0$), tapering gently inside sheltered coves/inlets ($w \to 0.35$) where local tidal-prism filling matters.

### Step 4 — Time Forcing & Depth-Dependent Turn Lag
- **Tide-rate forcing**: Fetches 3 days (`D-1..D+1`) of NOAA 6-minute metric tide heights (`interval=6`, MLLW) and computes the centered 48-minute rate $\dot{\eta}(t) = (\eta(t+24\text{m}) - \eta(t-24\text{m})) / 2880\text{ s}$.
- **Regional current forcing**: Fetches 3 days of NOAA `max_slack` current turns from the nearest NOAA current station and smoothly interpolates between turns using half-sine/cosine curves.
- **Depth-dependent turn lag**: Shallow water reverses first while deeper channels retain momentum and turn later:
  $$\tau(h) = \tau_{\max} \cdot \min\left(1,\; \frac{\arctan(0.12\,h)}{\arctan(0.12 \times 12)}\right)$$
  where $\tau_{\max}$ defaults to `60 minutes` (configurable in `course_area_config.json`), quantized into 5-minute forcing bins.

### Step 5 — Outputs & Presentation
- **Race Window Anchoring**: When `first_warning_time` is known from the SIs/schedule (e.g., `12:00 EST`), the tidal/current window anchors directly at `[warning, warning + 4h]` (`12:00–16:00`).
- **Main Briefing Page (`briefing.html.j2`)**: Shows **no map images**—only a concise 2×2 bulleted Tactical Tide & Current Brief, deep-channel vs. shallow-relief summary metrics, and a link to the Details page.
- **Tides & Currents Details Page (`tides_currents.html.j2`)**: Displays **hourly current map PNGs** (e.g., `12:00`, `13:00`, `14:00`, `15:00`, `16:00`) in a responsive **2-column grid** titled by date & time, with color-coded marine course marks (Green, Red, Yellow, Drop Marks), plus the **Modeled Currents at Course Marks & Zones** table and model parameter strip.
- **Isolated Boat Bundles (`src/export_boat_site.py`)**: Copies all referenced hourly PNG snapshots into `dist/<boat_slug>/<regatta_slug>/images/`.

### Strengths & Limitations
- **Strengths**: Generates localized on-course current estimates, shoreline-vs-channel relief percentages, turn-lag timing, and mark-by-mark hourly visuals for any US coastal venue without requiring an on-course NOAA current meter; basis caching makes multi-day series evaluations nearly instantaneous.
- **Limitations**:
  - **Unvalidated interior estimates**: Not calibrated against in-river ADCP measurements—always verify actual set/drift on the water before the start.
  - **No freshwater discharge or wind surge**: Driven purely by astronomical tide predictions and NOAA predicted regional currents; heavy rainfall runoff or strong sustained winds can shift turn times and speeds.
  - **Potential-flow approximation**: Does not simulate 3D stratification, turbulent back-eddies behind sharp breakwaters/headlands, or phase differences between multiple passes in multi-inlet barrier-island lagoons.
  - **US coastal coverage**: Relies on NOAA CO-OPS, NOAA ENC Direct, and NOAA NCEI coastal DEMs; non-tidal inland lakes (e.g., Great Lakes) and international venues gracefully fall back to Model 2.

---

## Model 4: Live NOAA PORTS Real-Time Nowcast Overlay (`live_nowcast`)

**Implementation:** `src/tools/noaa_tides.py` (`_fetch_live_ports_nowcast`)

### How It Works
- Runs automatically alongside Models 1, 2, or 3 **only when** both conditions hold:
  1. A live NOAA PORTS (`type=currents`) acoustic Doppler current meter lies within **`15.0 nm`** of the course.
  2. `race_date` equals **today's local date** (skipped with zero HTTP calls for future lookahead briefings).
- Fetches `product=currents&date=latest&bin=1` and attaches the observed speed (kt), set direction (°T), timestamp, and station distance onto `TidalCurrentBriefing.live_nowcast`.
- Synthesized in **Box 4 (*Observed vs. Predicted Anomaly Check*)** to flag whether wind or runoff is pushing real currents early, late, stronger, or weaker than harmonic or bathymetry-modeled predictions.

---

## Standalone Reference Prototype: Severn River Interactive Viewer

**Location:** `working/severn_current_viewer.html`

- A self-contained (~1.2 MB) single-file HTML/Canvas viewer specifically covering the **Lower Severn River and Annapolis Harbor** (Naval Academy Bridge to Greenbury Point).
- Uses the same underlying $h^{5/3}$ conductance + depth-lag mathematical technique as Model 3, but embeds a **precomputed static Severn River cell grid (`10,796` cells)** and base64 bathymetry image directly inside the HTML file.
- Fetches live 3-day NOAA predictions (`8575512` and `ACT6106`) directly from the browser at runtime and provides interactive controls not present in static briefing PNGs: date picker, 6-minute time scrubber, Play/Pause animation, 1×–10× zoom/pan, and live sliders for **Upstream tidal area (`10–40 km²`)** and **Deep-channel turn lag (`0–120 min`)**.
- Not coupled to the automated briefing pipeline; serves as an interactive exploratory tool and the mathematical reference for Model 3.

---

## Customizing a Regatta's Bathymetry Model (`course_area_config.json`)

After any boat briefing runs, inspect the auto-resolved area in `regattas/<slug>/course_area_resolved.json`. To lock in custom drop marks, refine a racing circle, or calibrate `upstream_area_km2` / `deep_channel_lag_min`, create `regattas/<slug>/course_area_config.json`:

```json
{
  "area_name": "Lower Severn River & Annapolis Harbor",
  "bbox": [-76.497, 38.959, -76.450, 39.001],
  "upstream_area_km2": 20.0,
  "deep_channel_lag_min": 60.0,
  "marks": [
    { "mark_id": "X1", "name": "Mark X1 (Drop Mark)", "latitude": 38.9921, "longitude": -76.4852 },
    { "mark_id": "X2", "name": "Mark X2 (Outer Drop Mark)", "latitude": 38.9684, "longitude": -76.4641 }
  ],
  "classes": {
    "J/105": {
      "area_name": "Circle Alpha (J/105)",
      "bbox": [-76.46, 38.92, -76.40, 38.97]
    }
  }
}
```

Any omitted fields continue to use automatic SI/ENC/DEM resolution.
