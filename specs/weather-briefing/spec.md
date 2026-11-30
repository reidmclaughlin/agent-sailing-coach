# Feature Spec: Pre-Race Weather Briefing (`weather-briefing`)

## 1. Goal
Add a deterministic, extensible weather briefing pipeline—starting with **OpenWeatherMap One Call API 4.0**—to the Regatta Morning Briefing Agent. Using resolved decimal venue coordinates and local race schedules, the pipeline fetches high-resolution **15-minute forecast timelines** and **official weather alerts**, normalizes all readings into sailboat-racing units, integrates tactical weather commentary and weather-aware checklist items via Gemini, and renders a clear weather briefing across `.html`, `.md`, and `.json` outputs while strictly staying within OpenWeatherMap's **1,000 free calls/day** limit.

---

## 2. Data Inputs & Environment Configuration
- **API Key:** `OPENWEATHERMAP_API_KEY` (with fallback alias `OWM_API_KEY`), loaded from environment or `.env` (supporting both `KEY=VALUE` and `export KEY=VALUE` syntax) via `src/agent/env.py`.
- **Daily Quota Cap:** Optional `OPENWEATHERMAP_DAILY_LIMIT` env var, defaulting to `900` calls/UTC-day (a 100-call safety buffer below the 1,000/day free tier).
- **Venue Coordinates:** Signed decimal `latitude` and `longitude` plus IANA `timezone` (e.g., `America/New_York`) resolved from NOR/SI documents or Nominatim geocoding.
- **Race Schedule:** Target race date (`YYYY-MM-DD`) and scheduled `first_warning_time` (e.g., `12:00 EST`).

---

## 3. Target Phases & Forecast Window
| Briefing Phase | Eligibility Rule | Forecast Target | Timeline Endpoint |
| --- | --- | --- | --- |
| `pre_day` | Always eligible when `target_date` falls within the 48-hour horizon | Target race day (`target_date`) | `/data/4.0/onecall/timeline/15min` (`15min`) |
| `pre_regatta` | Eligible only when Day 1 falls within the 48-hour horizon (0 API calls otherwise) | Day 1 (`race_days[0]`) | `/data/4.0/onecall/timeline/15min` (`15min`) |
| `end_of_day` | Eligible when the next scheduled race (`day_number + 1`) falls within the 48-hour hourly forecast horizon (0 API calls for weekly series or final day) | Next scheduled race day (`day_number + 1`) | `/data/4.0/onecall/timeline/1h` (`1h`, same sailing data points as pre-race brief) |

- **Race-Day Time Window:** Defaults to **2 hours before `first_warning_time` through 5 hours after `first_warning_time`** (e.g., `10:00–17:00` local for a `12:00` warning = 29 fifteen-minute steps). If `first_warning_time` is absent or unparseable, defaults to **`08:00–18:00` local** (41 steps). Both fit in a **single** 50-record (12.5-hour) API call.

---

## 4. Provider & Tool Contracts

### 4.1 Extensible Weather Provider Interface (`src/weather/`)
- `WeatherProvider` ABC (`src/weather/base.py`): `provider_name` and `fetch_race_day_forecast(...) -> WeatherFetchResult`.
- Provider Registry (`src/weather/registry.py`): `get_weather_provider()`, `register_weather_provider()`, `list_weather_providers()` defaulting to `"openweathermap"`.
- Deterministic unit converters (`src/weather/base.py`):
  - Wind speed & gusts: `m/s` → **knots (`kt`)** (`× 1.9438444924`, rounded to 1 decimal).
  - Wind direction: true meteorological degrees (`0–359°`) + 16-point compass cardinal (`N`, `NNE`, `NE`, ..., `NNW`).
  - Temperature & feels-like: `°C` → **°F** (and `°C` preserved in JSON).
  - Visibility: meters → **nautical miles (`nm`)** (`/ 1852.0`, rounded to 1 decimal) + raw meters preserved.

### 4.2 OpenWeatherMap One Call API 4.0 (`src/weather/openweathermap.py`)
- **15-Minute Timeline Endpoint:**
  `GET https://api.openweathermap.org/data/4.0/onecall/timeline/15min?lat={lat}&lon={lon}&start={unix_utc}&units=metric&appid={API_KEY}`
  - Enforces strict `10.0s` HTTP timeout via `httpx.Client`.
  - No automatic retry loops on error.
  - Pagination (`next`) followed only if needed to reach `window_end`, hard-capped at 1 extra page.
- **Alerts Detail Endpoint:**
  `GET https://api.openweathermap.org/data/4.0/onecall/alert/{alert_id}?appid={API_KEY}`
  - Collects and deduplicates unique `alert_id`s across all 15-minute steps in the race window.
  - Selects English (`en*`) description from `description[]`, falling back to the first entry.
- **Timestamps:** All timeline steps and alert `start_time`/`end_time` fields are converted to ISO-8601 strings with explicit venue local timezone offsets (via `zoneinfo.ZoneInfo`).

### 4.3 Local Caching & Daily Quota Guardrails
- **Local Persistence (`regattas/<slug>/weather/owm_<date>.json`):**
  - Stores `fetched_at`, `provider`, `request_window`, **sanitized raw API payloads** (`appid` stripped from `next`/`prev` URLs so files can be replayed offline in tests), and the **normalized `WeatherBriefing`**.
  - **1-hour (60-minute) TTL:** Re-runs without `--refresh` reuse the local file automatically when `<= 3600s` old (**0 API calls**). Passing `--refresh` forces a fresh fetch.
- **Alert Cache (`regattas/.owm_alerts_cache.json`):**
  - Caches resolved alert details keyed by `alert_id` so the same alert is never re-fetched across runs or regattas.
- **Persistent UTC Daily Call Ledger (`regattas/.owm_usage.json`):**
  - Tracks outbound timeline and alert calls per UTC calendar date (`YYYY-MM-DD`).
  - Blocks outbound requests once `OPENWEATHERMAP_DAILY_LIMIT` (default `900`) is reached, falling back to cached data if available and emitting a `data_warnings` entry.

### 4.4 Pydantic Models (`src/models/briefing.py`)
- `WeatherAlert`, `WeatherTimelineStep`, `WeatherBriefing`, and `RegattaBriefing.weather_briefing: WeatherBriefing | None = None`.

### 4.5 Gemini Function Calling Tool (`src/agent/briefing_agent.py`)
- Tool `get_weather_forecast(latitude, longitude, target_date, timezone, first_warning_time)` exposed when the briefing phase is weather-eligible.
- Authoritative deterministic fields (`timeline`, `alerts`, `wind_range_kts`, `dominant_wind_dir`, `temp_range_f`, `min_visibility_nm`, `fetched_at`, coordinates) are deterministically attached onto `RegattaBriefing.weather_briefing` after Stage 2 so Gemini never hallucinates or drops forecast numbers or alerts while contributing `headline_summary`, `tactical_notes`, and weather-aware `action_items`.

---

## 5. Edge Cases & Security Constraints
- Missing `OPENWEATHERMAP_API_KEY`, HTTP `401`/`403`/`429`/`5xx`, or timeouts must never crash briefing generation — surface clear `data_warnings`.
- Pre-flight 48-hour horizon check ensures dates in the past or >48 hours ahead make **0 HTTP calls**.
- Never write or log `appid` / `OPENWEATHERMAP_API_KEY` in `data_warnings`, CLI output, cache files, or generated briefings.

---

## 6. Acceptance Criteria
- [ ] `src/weather/` provides an extensible `WeatherProvider` interface, registry, unit converters, and `OpenWeatherMapOneCall4Provider`.
- [ ] Forecasts are saved locally at `regattas/<slug>/weather/owm_<date>.json` (sanitized raw + normalized) and reused with 0 API calls when `<= 1 hour` old unless `--refresh` is passed.
- [ ] Daily UTC call ledger (`regattas/.owm_usage.json`) enforces the daily limit (default `900`, respecting the 1,000/day free tier) and alert IDs are cached in `.owm_alerts_cache.json`.
- [ ] Phase eligibility covers `pre_day` (within 48h), `pre_regatta` (Day 1 within 48h), and `end_of_day` (next race within 24h).
- [ ] Standalone HTML, Markdown, and JSON briefings render active weather alerts, summary stats, tactical commentary, and the 15-minute forecast timeline table.
- [ ] Offline unit tests pass via `.venv/bin/pytest -v` covering unit conversions, timeline parsing & pagination, alert resolution, 1-hour cache TTL, daily quota enforcement, API key scrubbing, phase eligibility, and mocked agent + renderer integration.
