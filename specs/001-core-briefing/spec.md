# Feature Spec 001: Pre-Race Tactical Morning Briefing

## 1. Goal
Generate a concise, actionable pre-race tactical briefing for a specified regatta location, date, and warning signal time by correlating NOAA tidal current predictions with NWS marine wind forecasts.

## 2. Data Inputs & Tools
- `get_noaa_currents(station_id: str, date: str)` -> Queries NOAA CO-OPS Predictions API for slack times, max flood, and max ebb within +/- 3 hours of the race window.
- `get_nws_wind_forecast(lat: float, lon: float, window_hours: int)` -> Queries NWS API gridpoints for hourly wind speed (knots), wind direction (true degrees), and gusts.

## 3. Output Format
Structured Markdown brief containing:
1. **Current Window Summary** (exact slack/max drift times in local time)
2. **Wind Trend** (direction shifts, velocity changes, stability)
3. **Tactical Takeaways** (favored side of course, current relief strategy, line bias notes)

## 4. Edge Cases & Constraints
- If a NOAA station is offline or returns empty predictions, return an explicit fallback warning rather than guessing current velocity.
- Convert NWS wind speeds from mph or m/s strictly to knots.

## 5. Acceptance Criteria
- [ ] Running `python src/main.py --station CB0301 --lat 38.97 --lon -76.48 --start "2026-05-16T11:00:00-04:00"` outputs a valid tactical brief.
- [ ] All timestamps in the final brief match the local timezone offset provided.
- [ ] Unit tests verify coordinate conversion and unit normalization (mph -> knots).