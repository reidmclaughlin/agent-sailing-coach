import hashlib
import json
import math
import re
from datetime import date, datetime
from pathlib import Path
from jinja2 import Environment, FileSystemLoader, select_autoescape

from src.models.briefing import RegattaBriefing

_COMPASS_16 = (
    "N", "NNE", "NE", "ENE",
    "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW",
    "W", "WNW", "NW", "NNW",
)


def _degrees_to_cardinal(deg: float) -> str:
    return _COMPASS_16[int((deg % 360.0) / 22.5 + 0.5) % 16]

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
COURSE_PAGE_FILENAME = "courses_marks_diagrams.html"
QUICK_TUNE_PAGE_FILENAME = "quick_tune_reference.html"
_COURSE_FINGERPRINT_RE = re.compile(r"<!--\s*course-fingerprint:\s*([0-9a-f]{64})\s*-->")
_QUICK_TUNE_FINGERPRINT_RE = re.compile(r"<!--\s*quick-tune-fingerprint:\s*([0-9a-f]{64})\s*-->")

_PHASE_LABELS = {
    "pre_regatta": "Pre-Regatta",
    "pre_day": "Morning / Pre-Day",
    "end_of_day": "End of Day",
}


def quick_tune_band_anchor_id(band: object) -> str:
    """Return a deterministic HTML id anchor for a WindConditionSetup row on quick_tune_reference.html."""
    parts = [
        str(getattr(band, "band_name", "") or ""),
        str(getattr(band, "hull_variant", "") or ""),
        str(getattr(band, "sail_suite", "") or ""),
    ]
    slug = re.sub(r"[^a-z0-9]+", "-", "-".join(parts).lower()).strip("-")
    return f"band-{slug or 'default'}"


def resolve_regatta_relpath(relpath: str, regatta_asset_prefix: str = "../") -> str:
    """Adjust a regatta-relative asset path (e.g. `../images/foo.png`) for nested boat subfolders."""
    if not relpath:
        return relpath
    if relpath.startswith("../") and regatta_asset_prefix != "../":
        return regatta_asset_prefix + relpath[3:]
    return relpath


_TIDAL_SENTENCE_SPLIT_RE = re.compile(
    r"(?<!\bNo)(?<!\bSt)(?<!\bDr)(?<!\bPt)(?<!\bFt)(?<!\bMt)(?<!\bapprox)(?<!\be\.g)(?<!\bi\.e)"
    r"(?<=[.!?])\s+(?=[A-Z0-9])"
)


def format_tidal_bullets(text: str) -> list[tuple[str, str]]:
    """Convert a Tactical Tide & Current narrative string into scannable (lead_label, body) bullet pairs.

    Supports both newline-separated bullets (preferred Stage 2 output) and legacy single-paragraph strings
    (splitting cleanly on sentence boundaries while preserving decimal numbers like 0.13 kt or 3.20 nm).
    """
    raw = (text or "").strip()
    if not raw:
        return []

    raw_lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(raw_lines) > 1:
        chunks = raw_lines
    else:
        # Legacy single-paragraph fallback: split on sentence boundaries without breaking decimals or parentheticals
        parts: list[str] = []
        depth = 0
        start = 0
        s = raw_lines[0]
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if ch == "(":
                depth += 1
            elif ch == ")" and depth > 0:
                depth -= 1
            elif depth == 0 and ch in ".!?" and i + 1 < n and s[i + 1].isspace():
                # Avoid splitting on decimals (e.g., 0.13), common abbreviations, or mid-acronym
                prev_ch = s[i - 1] if i > 0 else ""
                next_non_space = s[i + 1 :].lstrip()
                nxt_ch = next_non_space[0] if next_non_space else ""
                tail_word = re.search(r"([A-Za-z]+)$", s[start:i])
                tail_lower = tail_word.group(1).lower() if tail_word else ""
                is_abbrev = tail_lower in {"no", "st", "dr", "pt", "ft", "mt", "approx", "vs", "e", "i"}
                if not (ch == "." and prev_ch.isdigit() and nxt_ch.isdigit()) and not is_abbrev and (nxt_ch.isupper() or nxt_ch.isdigit()):
                    seg = s[start : i + 1].strip()
                    if seg:
                        parts.append(seg)
                    start = i + 1
                    while start < n and s[start].isspace():
                        start += 1
                    i = start
                    continue
            i += 1
        rem = s[start:].strip()
        if rem:
            parts.append(rem)
        chunks = parts if parts else raw_lines

    bullets: list[tuple[str, str]] = []
    for chunk in chunks:
        cleaned = re.sub(r"^\s*[-*•]\s*", "", chunk).strip()
        if not cleaned:
            continue
        # Detect bolded or plain lead-in label before a colon (e.g., "**12:00–13:30 (Ebb):** ..." or "Race 1: ...")
        m_bold = re.match(r"^\*\*([^*]{2,56}?)\*\*\s*:?\s*(.+)$", cleaned)
        if m_bold:
            lbl = m_bold.group(1).strip().rstrip(":")
            body = m_bold.group(2).strip().replace("**", "")
            bullets.append((lbl, body))
            continue
        cleaned_no_bold = cleaned.replace("**", "")
        # Match lead-in label before colon (avoid splitting on HH:MM time colons like "12:00 EST")
        m_colon = re.match(r"^([^:\n]{2,48}?(?:\s*\([^)\n]{1,30}\))?)\s*:\s+(.+)$", cleaned_no_bold)
        if m_colon and not re.search(r"\d$", m_colon.group(1)):
            bullets.append((m_colon.group(1).strip(), m_colon.group(2).strip()))
            continue
        # Handle time-prefixed lead-ins like "12:00–13:30 EST (Race 1): ..."
        m_time_lbl = re.match(r"^(\d{1,2}:\d{2}(?:[–\-]\d{1,2}:\d{2})?(?:\s+[A-Z]{2,4})?(?:\s*\([^)\n]{1,36}\))?)\s*:\s+(.+)$", cleaned_no_bold)
        if m_time_lbl:
            bullets.append((m_time_lbl.group(1).strip(), m_time_lbl.group(2).strip()))
            continue
        bullets.append(("", cleaned_no_bold))

    return bullets


def safe_notice_board_url(briefing: RegattaBriefing) -> str:
    """Return a valid http(s) Official Notice Board URL, never a `manual://` pseudo-URI."""
    candidates: list[str] = []
    for raw in (
        getattr(briefing.regatta_summary, "official_notice_board_url", "") or "",
        getattr(briefing, "event_url", "") or "",
    ):
        url = str(raw).strip()
        if url.lower().startswith(("http://", "https://")):
            candidates.append(url)
    if not candidates:
        return ""
    if len(candidates) >= 2:
        first, second = candidates[0].rstrip("/"), candidates[1].rstrip("/")
        # Prefer a specific event URL over a bare domain homepage (e.g. regattanetwork.com/event/31919 vs regattanetwork.com)
        if second.lower().startswith(first.lower() + "/"):
            return candidates[1]
    return candidates[0]


def _jinja_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["quick_tune_band_anchor"] = quick_tune_band_anchor_id
    env.filters["resolve_regatta_path"] = resolve_regatta_relpath
    env.filters["tidal_bullets"] = format_tidal_bullets
    env.globals["notice_board_url"] = safe_notice_board_url
    return env


def _format_days_covered(days: list[int]) -> str:
    if not days:
        return ""
    if len(days) == 1:
        return f"Day {days[0]}"
    if len(days) == 2:
        return f"Days {days[0]} & {days[1]}"
    return "Days " + ", ".join(str(d) for d in days[:-1]) + f" & {days[-1]}"


def _render_competitor_feedback_overview_markdown(
    briefing: RegattaBriefing,
    *,
    include_notes: bool = True,
    regatta_asset_prefix: str = "../",
) -> list[str]:
    cf = briefing.competitor_feedback
    if not cf or not (briefing.boat_name_focus or "").strip():
        return []
    has_overview = bool(
        cf.summary
        or cf.observed_conditions
        or cf.tactical_and_execution_themes
        or cf.coaching_recommendations
    )
    if not has_overview and not (include_notes and cf.competitor_notes):
        return []

    is_prior = briefing.phase == "pre_day" or cf.scope == "previous_days"
    days_label = _format_days_covered(cf.days_covered)
    if is_prior:
        heading = (
            f"## Prior-Day Competitor Feedback & Lessons Learned ({days_label})"
            if days_label
            else "## Prior-Day Competitor Feedback & Lessons Learned"
        )
        coaching_heading = "### Coaching Focus for Today's Racing"
    else:
        heading = (
            f"## Competitor Feedback & On-Water Debrief ({days_label})"
            if days_label
            else "## Competitor Feedback & On-Water Debrief"
        )
        coaching_heading = "### Coaching Focus for Next Race Day"

    lines: list[str] = [heading, ""]
    meta_parts: list[str] = []
    if cf.submissions_count:
        meta_parts.append(f"**Submissions:** {cf.submissions_count}")
    if days_label:
        meta_parts.append(f"**Days Covered:** {days_label}")
    if cf.source_files:
        links = ", ".join(f"[`{fname}`]({regatta_asset_prefix}feedback/{fname})" for fname in cf.source_files)
        meta_parts.append(f"**Source Notes:** {links}")
    if meta_parts:
        lines.append("- " + " · ".join(meta_parts))
        lines.append("")

    if cf.summary:
        lines.extend([cf.summary, ""])

    if cf.observed_conditions:
        lines.extend(["### Observed Conditions on the Water", ""])
        for item in cf.observed_conditions:
            lines.append(f"- {item}")
        lines.append("")

    if cf.tactical_and_execution_themes:
        lines.extend(["### Tactical & Execution Themes", ""])
        for item in cf.tactical_and_execution_themes:
            lines.append(f"- {item}")
        lines.append("")

    if cf.coaching_recommendations:
        lines.extend([coaching_heading, ""])
        for item in cf.coaching_recommendations:
            lines.append(f"- {item}")
        lines.append("")

    if include_notes and cf.competitor_notes:
        lines.extend(
            _render_competitor_debrief_notes_markdown(
                briefing,
                heading_level="###",
                regatta_asset_prefix=regatta_asset_prefix,
            )
        )

    return lines


def _render_competitor_debrief_notes_markdown(
    briefing: RegattaBriefing,
    *,
    heading_level: str = "##",
    regatta_asset_prefix: str = "../",
) -> list[str]:
    cf = briefing.competitor_feedback
    if not cf or not cf.competitor_notes or not (briefing.boat_name_focus or "").strip():
        return []
    note_heading_level = "###" if heading_level == "##" else "####"
    lines: list[str] = [f"{heading_level} Competitor Debrief Notes", ""]
    for note in cf.competitor_notes:
        tag_parts: list[str] = []
        if note.day_number is not None:
            tag_parts.append(f"Day {note.day_number}")
        if note.race_date:
            tag_parts.append(note.race_date)
        if note.author:
            tag_parts.append(f"by {note.author}")
        tag_suffix = f" ({' · '.join(tag_parts)})" if tag_parts else ""
        lines.append(f"{note_heading_level} {note.boat_name}{tag_suffix}")
        if note.source_file:
            lines.append(f"- **Source File:** [`{note.source_file}`]({regatta_asset_prefix}feedback/{note.source_file})")
        if note.crew_summary:
            lines.append(f"- **Crew:** {note.crew_summary}")
        if note.conditions_observed:
            lines.append(f"- **Observed Conditions:** {note.conditions_observed}")
        for hl in note.race_highlights:
            lines.append(f"- {hl}")
        if note.key_takeaways:
            lines.append("- **Key Takeaways:**")
            for tk in note.key_takeaways:
                lines.append(f"  - {tk}")
        lines.append("")
    return lines


def _render_results_recap_markdown(briefing: RegattaBriefing) -> list[str]:
    if not briefing.results_recap:
        return []
    boat_label = briefing.boat_name_focus or "Target Boat"
    lines: list[str] = ["## Standings & Race Results Recap", ""]
    for div in briefing.results_recap:
        lines.append(f"### {div.division} ({div.boats_count} boats, {div.races_completed} race(s))")
        if div.highlighted_boat_summary:
            lines.append(f"- **Target Boat:** {div.highlighted_boat_summary}")
        if div.target_boat_day_impact:
            lines.append(f"- **Today's Impact on {boat_label}:** {div.target_boat_day_impact}")
        for b in div.top_boats:
            lines.append(f"- {b}")
        if div.race_by_race_impact:
            lines.extend(["", "#### Race-by-Race Impact on Overall Standings", ""])
            for note in div.race_by_race_impact:
                if note.target_boat_impact:
                    lines.append(f"- **{note.race_label} — {boat_label} Impact:** {note.target_boat_impact}")
                    if note.overall_impact:
                        lines.append(f"  - *Fleet & Rival Context:* {note.overall_impact}")
                else:
                    lines.append(f"- **{note.race_label}:** {note.overall_impact}")
        if div.key_takeaways:
            if div.race_by_race_impact:
                lines.append("")
            lines.append(f"- *Takeaway:* {div.key_takeaways}")
        lines.append("")
    return lines


def _render_schedule_markdown(briefing: RegattaBriefing, *, heading: str = "## Racing Schedule") -> list[str]:
    if not briefing.regatta_summary.race_days:
        return []
    lines: list[str] = [
        heading,
        "",
        "| Day | Date | Weekday | First Warning | Races | Notes |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for rd in briefing.regatta_summary.race_days:
        races = str(rd.scheduled_races) if rd.scheduled_races is not None else "TBD"
        lines.append(
            f"| Day {rd.day_number} | {rd.date} | {rd.day_of_week} | "
            f"{rd.first_warning_time or 'TBD'} | {races} | {rd.notes} |"
        )
    lines.append("")
    return lines


def _render_weather_markdown(briefing: RegattaBriefing) -> list[str]:
    if not briefing.weather_briefing:
        return []
    wb = briefing.weather_briefing
    wb_heading = wb.forecast_context or (
        "Next-Day Weather Lookahead" if briefing.phase == "end_of_day" else "Pre-Race Weather Briefing"
    )
    lines: list[str] = [f"## {wb_heading}", ""]
    if wb.alerts:
        lines.extend(["### Active Weather Alerts", ""])
        for al in wb.alerts:
            sender = f" ({al.sender_name})" if al.sender_name else ""
            span = f" `{al.start_time}` to `{al.end_time}`" if al.start_time or al.end_time else ""
            lines.append(f"- **{al.event}**{sender}{span}: {al.description}")
        lines.append("")
    if wb.headline_summary:
        lines.extend([wb.headline_summary, ""])
    meta_bits: list[str] = []
    if wb.wind_range_kts:
        meta_bits.append(f"**Wind:** {wb.wind_range_kts}")
    if wb.dominant_wind_dir:
        meta_bits.append(f"**Direction:** {wb.dominant_wind_dir}")
    if wb.temp_range_f:
        meta_bits.append(f"**Temp:** {wb.temp_range_f}")
    if wb.min_visibility_nm is not None:
        meta_bits.append(f"**Min Visibility:** {wb.min_visibility_nm:.1f} nm")
    if meta_bits:
        lines.append("- " + " · ".join(meta_bits))
    if wb.window_start and wb.window_end:
        lines.append(f"- **Forecast Window:** `{wb.window_start}` to `{wb.window_end}` (`{wb.timezone}`)")
    if wb.fetched_at:
        lines.append(f"- **Provider & Fetched At:** `{wb.provider}` at `{wb.fetched_at}`")
    if wb.availability_note:
        lines.append(f"- *Note:* {wb.availability_note}")
    lines.append("")
    if wb.tactical_notes:
        lines.extend(["### Weather Tactical Takeaways", ""])
        for note in wb.tactical_notes:
            lines.append(f"- {note}")
        lines.append("")
    if wb.timeline:
        timeline_heading = (
            "### 1-Hour Forecast Timeline" if wb.timeline_resolution == "1h" else "### 15-Minute Forecast Timeline"
        )
        lines.extend(
            [
                timeline_heading,
                "",
                "| Local Time | Wind (kt) | Gust (kt) | Direction | Conditions | Precip % | Temp (°F) | Visibility (nm) | Pressure (hPa) |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for step in wb.timeline:
            gust_txt = f"{step.wind_gust_kts:.1f}" if step.wind_gust_kts is not None else "—"
            dir_txt = f"{step.wind_deg:03d}° {step.wind_cardinal}".strip()
            cond_txt = step.weather_description or step.weather_main or "—"
            pop_txt = f"{step.precip_prob_pct}%" if step.precip_prob_pct is not None else "—"
            vis_txt = f"{step.visibility_nm:.1f}" if step.visibility_nm is not None else "—"
            pres_txt = str(step.pressure_hpa) if step.pressure_hpa is not None else "—"
            alert_mark = " ⚠️" if step.alert_ids else ""
            lines.append(
                f"| {step.local_time_label}{alert_mark} | {step.wind_speed_kts:.1f} | {gust_txt} | "
                f"{dir_txt} | {cond_txt} | {pop_txt} | {step.temp_f:.0f}°F | {vis_txt} | {pres_txt} |"
            )
        lines.append("")
    return lines


def _render_daily_weather_markdown(briefing: RegattaBriefing) -> list[str]:
    if (
        briefing.phase != "pre_regatta"
        or not briefing.daily_weather
        or not briefing.daily_weather.days
    ):
        return []
    dw = briefing.daily_weather
    lines: list[str] = [
        f"## Regatta Daily Weather Outlook ({len(dw.days)} Race Day{'s' if len(dw.days) != 1 else ''})",
        "",
    ]
    if dw.headline_summary:
        lines.extend([dw.headline_summary, ""])
    meta_bits: list[str] = []
    if dw.wind_summary_kts:
        meta_bits.append(f"**Wind:** {dw.wind_summary_kts}")
    if dw.temp_summary_f:
        meta_bits.append(f"**Temperature:** {dw.temp_summary_f}")
    if dw.precip_summary:
        meta_bits.append(f"**Precipitation:** {dw.precip_summary}")
    if meta_bits:
        lines.append("- " + " · ".join(meta_bits))
    if dw.fetched_at:
        lines.append(f"- **Provider & Fetched At:** `{dw.provider}` at `{dw.fetched_at}`")
    if dw.availability_note:
        lines.append(f"- *Note:* {dw.availability_note}")
    lines.append("")

    lines.extend(
        [
            "### Daily Aggregation Weather Data (OpenWeatherMap One Call API 4.0)",
            "",
            "| Race Day | Date | Temp Day (°F) | Low–High (°F) | Wind (kt) | Direction | Precipitation | Conditions |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for d in dw.days:
        day_lbl = f"Day {d.day_number}" if d.day_number is not None else "Race Day"
        date_lbl = f"{d.date} ({d.day_of_week})" if d.day_of_week else d.date
        t_day = (
            f"{d.temp_day_f:.0f}°F ({d.temp_day_c:.1f}°C)"
            if d.temp_day_f is not None and d.temp_day_c is not None
            else (f"{d.temp_day_f:.0f}°F" if d.temp_day_f is not None else "—")
        )
        t_lh = (
            f"{d.temp_min_f:.0f}°F–{d.temp_max_f:.0f}°F"
            if d.temp_min_f is not None and d.temp_max_f is not None
            else "—"
        )
        if d.wind_speed_kts is not None:
            w_txt = f"{d.wind_speed_kts:.1f} kt"
            if d.wind_gust_kts is not None and d.wind_gust_kts > d.wind_speed_kts:
                w_txt += f" (gust {d.wind_gust_kts:.1f} kt)"
        else:
            w_txt = "—"
        dir_txt = f"{d.wind_deg:03d}° {d.wind_cardinal}".strip() if d.wind_deg is not None else "—"
        p_txt = f"{d.precip_mm:.1f} mm ({d.precip_in:.2f} in)" if d.precip_mm > 0.0 else "0.0 mm"
        if d.precip_prob_pct is not None:
            p_txt += f" · {d.precip_prob_pct}%"
        cond_txt = d.weather_description or d.weather_main or "—"
        lines.append(
            f"| {day_lbl} | {date_lbl} | {t_day} | {t_lh} | {w_txt} | {dir_txt} | {p_txt} | {cond_txt} |"
        )
    lines.append("")

    if dw.tactical_notes:
        lines.extend(["### Pre-Regatta Weather Prep Takeaways", ""])
        for note in dw.tactical_notes:
            lines.append(f"- {note}")
        lines.append("")
    return lines


def _render_tidal_markdown(
    briefing: RegattaBriefing,
    *,
    regatta_asset_prefix: str = "../",
) -> list[str]:
    if briefing.phase == "pre_regatta" or not briefing.tidal_current_briefing:
        return []
    tb = briefing.tidal_current_briefing
    if tb.tactical_weighting == "bathymetry_modeled_current":
        mode_tag = "Bathymetry-Modeled Currents (Estimate)"
    elif tb.tactical_weighting == "tide_primary_current_summary":
        mode_tag = "Tide-Primary Mode"
    else:
        mode_tag = "Local Current + Tide"
    lines: list[str] = [
        f"## Tactical Tide & Current Brief ({tb.race_date} · {tb.window_start_hhmm}–{tb.window_end_hhmm} · {mode_tag})",
        "",
    ]
    if tb.tactical_weighting == "bathymetry_modeled_current" and tb.modeled_currents is not None:
        mc = tb.modeled_currents
        lines.extend(
            [
                f"> **Bathymetry-Modeled Current Estimate (`{mc.dem_source}`, `{mc.regime}`):** "
                f"Deep channel avg **{mc.deep_channel_mean_kts:.2f} kt** vs. shallow nearshore avg **{mc.shallow_mean_kts:.2f} kt** "
                f"(**~{mc.shoreline_relief_pct:.0f}% shallow current relief**; deep channel turns ~**{mc.turn_lag_spread_min:.0f} min** later than shallows). "
                f"{mc.disclaimer}",
                "",
            ]
        )
    elif tb.tactical_weighting == "tide_primary_current_summary":
        dist_txt = (
            f"{tb.nearest_current_distance_nm:.2f} nm"
            if tb.nearest_current_distance_nm is not None
            else "unavailable"
        )
        lines.extend(
            [
                f"> **Tide-Primary Tactical Weighting:** Nearest NOAA current prediction station is `{dist_txt}` from the course "
                f"(> `{tb.current_proximity_threshold_nm:.2f} nm`). Tactics are weighted toward tidal predictions; "
                "distant current tables below are provided as regional reference for potential impact only — confirm actual set/drift on the water.",
                "",
            ]
        )
    if tb.tide_station:
        lines.append(
            f"- **Nearest Tide Station:** `{tb.tide_station.station_id}` — {tb.tide_station.name} "
            f"({tb.tide_station.distance_nm:.2f} nm)"
        )
    if tb.current_stations:
        st_bits = [
            f"`{cs.station.station_id}` — {cs.station.name} "
            f"({'Reference' if cs.station.station_type == 'R' else 'Subordinate'}, "
            f"{'Local' if cs.is_local_to_course else 'Distant Reference'}, {cs.station.distance_nm:.2f} nm)"
            for cs in tb.current_stations
        ]
        lines.append("- **Current Prediction Stations:** " + "; ".join(st_bits))
    if tb.live_nowcast:
        ln = tb.live_nowcast
        dir_s = f"{ln.direction_deg:.0f}°T" if ln.direction_deg is not None else "—"
        lines.append(
            f"- **Live PORTS Nowcast:** `{ln.station.station_id}` ({ln.station.name}, {ln.station.distance_nm:.2f} nm) — "
            f"**{ln.speed_kts:.2f} kt @ {dir_s}** (Bin {ln.bin_number} at `{ln.local_time_label}`)"
        )
    else:
        lines.append("- **Live PORTS Nowcast:** Not available (no PORTS meter within 15 nm or non-today race date)")
    lines.append(f"- **Race Window:** `{tb.window_start}` to `{tb.window_end}` (`{tb.timezone}`)")
    lines.append("")

    if tb.tactical_analysis:
        ta = tb.tactical_analysis

        def _append_tidal_section(heading: str, content: str) -> None:
            bullets = format_tidal_bullets(content)
            if not bullets:
                return
            lines.extend([heading, ""])
            for lbl, body in bullets:
                if lbl:
                    lines.append(f"- **{lbl}:** {body}")
                else:
                    lines.append(f"- {body}")
            lines.append("")

        _append_tidal_section(f"### 1. Race Window Timeline ({tb.window_start_hhmm}–{tb.window_end_hhmm})", ta.race_window_timeline)
        _append_tidal_section("### 2. Starting Strategy & Line Bias", ta.starting_strategy_and_line_bias)
        _append_tidal_section("### 3. Upwind & Downwind Relief / Conveyor Strategy", ta.upwind_downwind_relief_strategy)
        _append_tidal_section("### 4. Observed vs. Predicted Anomaly Check", ta.observed_vs_predicted_anomaly)

    if tb.modeled_currents is not None:
        mc = tb.modeled_currents
        if mc.spot_currents:
            lines.extend(
                [
                    "### Modeled Currents at Course Marks & Zones (Estimate)",
                    "",
                    "| Mark / Zone | Depth | Start | Mid-Race | Finish | Peak | Turn Lag |",
                    "| --- | --- | --- | --- | --- | --- | --- |",
                ]
            )
            for sp in mc.spot_currents:
                by_slot = {s.slot: s for s in sp.samples}

                def _fmt_s(slot_name: str) -> str:
                    s = by_slot.get(slot_name)
                    if s is None:
                        return "—"
                    if s.set_deg is None or s.speed_kts < 0.02:
                        return f"{s.speed_kts:.2f} kt (Slack)"
                    return f"{s.speed_kts:.2f} kt @ {s.set_deg:.0f}°T ({s.set_cardinal})"

                peak_s = f"{sp.peak_speed_kts:.2f} kt ({sp.peak_time_label})" if sp.peak_time_label else f"{sp.peak_speed_kts:.2f} kt"
                lines.append(
                    f"| {sp.name} | {sp.depth_m:.1f} m ({sp.depth_ft:.0f} ft) | "
                    f"{_fmt_s('start')} | {_fmt_s('mid')} | {_fmt_s('finish')} | {peak_s} | ~{sp.turn_lag_min:.0f} min |"
                )
            lines.append("")
        if mc.snapshot_images:
            lines.extend(["### Modeled Current Map Snapshots", ""])
            for snap in mc.snapshot_images:
                img_href = resolve_regatta_relpath(snap.image_path, regatta_asset_prefix)
                lines.append(f"#### {snap.title}")
                lines.append("")
                lines.append(f"![{snap.title}]({img_href})")
                if snap.caption:
                    lines.append(f"*{snap.caption}*")
                lines.append("")

    if tb.tide_events:
        lines.extend(
            [
                "### Tide Predictions (MLLW)",
                "",
                "| Local Time | Type | Height (ft) | In Race Window |",
                "| --- | --- | --- | --- |",
            ]
        )
        for ev in tb.tide_events:
            ev_label = "High" if ev.event_type == "H" else "Low"
            win_mark = "Yes" if ev.in_race_window else "No"
            lines.append(f"| {ev.local_time_label} | {ev_label} | {ev.height_ft:.2f} ft | {win_mark} |")
        lines.append("")

    for cs in tb.current_stations:
        st_kind = "Reference (R)" if cs.hourly_curve_supported else f"Subordinate ({cs.station.station_type or 'S'})"
        prox_label = "Local" if cs.is_local_to_course else "Distant Reference"
        heading_prefix = "Current Turns" if cs.is_local_to_course else "Distant Current Reference"
        if cs.max_slack_events:
            lines.extend(
                [
                    f"### {heading_prefix} — {cs.station.name} (`{cs.station.station_id}`, {st_kind}, {prox_label}, {cs.station.distance_nm:.2f} nm)",
                    "",
                    "| Local Time | Event | Speed (kt) | Set (°T) | In Race Window |",
                    "| --- | --- | --- | --- | --- |",
                ]
            )
            for ev in cs.max_slack_events:
                dir_txt = f"{ev.direction_deg:05.1f}°T" if ev.direction_deg is not None else "—"
                win_mark = "Yes" if ev.in_race_window else "No"
                lines.append(
                    f"| {ev.local_time_label} | {ev.event_type.title()} | {ev.velocity_kts:.2f} | {dir_txt} | {win_mark} |"
                )
            lines.append("")
        if cs.hourly_race_window:
            hr_prefix = (
                "Hourly Race-Window Current Curve"
                if cs.is_local_to_course
                else "Distant Hourly Current Reference (Race Window)"
            )
            lines.extend(
                [
                    f"#### {hr_prefix} — {cs.station.name} (`{cs.station.station_id}`, {cs.station.distance_nm:.2f} nm)",
                    "",
                    "| Local Time | State | Speed (kt) | Set (°T) |",
                    "| --- | --- | --- | --- |",
                ]
            )
            for pt in cs.hourly_race_window:
                dir_txt = f"{pt.direction_deg:05.1f}°T" if pt.direction_deg is not None else "—"
                lines.append(
                    f"| {pt.local_time_label} | {pt.state.title()} | {pt.velocity_kts:.2f} | {dir_txt} |"
                )
            lines.append("")
    return lines


def _format_rig_entries_md(entries: list) -> str:
    if not entries:
        return "—"
    return "; ".join(
        f"**{e.control}:** {e.setting}" + (f" ({e.notes})" if e.notes else "")
        for e in entries
    )


def _format_band_range(wind_min_kts: float, wind_max_kts: float | None) -> str:
    if wind_max_kts is None:
        return f"{wind_min_kts:g}+ kt"
    return f"{wind_min_kts:g}–{wind_max_kts:g} kt"


def _render_boat_setup_markdown(briefing: RegattaBriefing) -> list[str]:
    bs = briefing.boat_setup_briefing
    if not bs:
        return []

    mode_tag = "Forecast-Matched" if bs.forecast_matched else "Base Rig & Quick-Tune Reference"
    class_suffix = f" ({bs.boat_class})" if bs.boat_class else ""
    lines: list[str] = [
        f"## Boat Setup & Tuning — {bs.boat_name}{class_suffix} ({mode_tag})",
        "",
    ]

    meta_bits: list[str] = []
    if bs.tuning_guide_title:
        meta_bits.append(f"**Tuning Guide:** {bs.tuning_guide_title}")
    if bs.source_pdf:
        meta_bits.append(f"**Source PDF:** `{bs.source_pdf}`")
    if bs.rig_gauge_type:
        meta_bits.append(f"**Gauge:** {bs.rig_gauge_type}")
    if bs.hull_variant_selected:
        meta_bits.append(f"**Hull Variant:** {bs.hull_variant_selected}")
    if meta_bits:
        lines.append("- " + " · ".join(meta_bits))
    if bs.forecast_wind_summary:
        lines.append(f"- **Forecast Wind Profile:** {bs.forecast_wind_summary}")
    if bs.sail_selection_summary:
        lines.append(f"- **Sail Selection (by Wind Strength):** {bs.sail_selection_summary}")
    if bs.custom_notes:
        lines.append(f"- **Boat Custom Notes:** {bs.custom_notes}")
    if bs.availability_note:
        lines.append(f"- *Note:* {bs.availability_note}")
    lines.append("")

    if bs.setup_headline:
        lines.extend([bs.setup_headline, ""])

    if bs.wind_analysis and bs.wind_analysis.detected_patterns:
        lines.extend(["### Detected Forecast Wind Patterns", ""])
        for pat in bs.wind_analysis.detected_patterns:
            lines.append(f"- **{pat.label}:** {pat.evidence}")
        lines.append("")

    if bs.dock_out_rig_plan:
        lines.extend(["### Dock-Out Rig & Setup Plan", ""])
        for item in bs.dock_out_rig_plan:
            lines.append(f"- {item}")
        lines.append("")

    if bs.on_water_transition_plan:
        lines.extend(["### On-Water Transition Plan", ""])
        for item in bs.on_water_transition_plan:
            lines.append(f"- {item}")
        lines.append("")

    if bs.sail_and_crew_setup:
        lines.extend(["### Sail Trim & Crew Placement", ""])
        for item in bs.sail_and_crew_setup:
            lines.append(f"- {item}")
        lines.append("")

    if bs.recommended_sails:
        lines.extend(
            [
                "### Sail & Batten Selection by Wind Strength",
                "",
                "| Sail / Suite / Batten | Wind Range | Conditions / Notes | Source |",
                "| --- | --- | --- | --- |",
            ]
        )
        for sr in bs.recommended_sails:
            cond_notes = " — ".join(p for p in (sr.conditions, sr.notes) if p) or "—"
            lines.append(
                f"| **{sr.sail_or_suite}** | {_format_band_range(sr.wind_min_kts, sr.wind_max_kts)} | "
                f"{cond_notes} | {sr.source_section or '—'} |"
            )
        lines.append("")

    # Wind band table: primary + transition bands (forecast matched) OR full reference bands (fallback)
    band_rows: list[tuple[str, object]] = []
    if bs.forecast_matched:
        if bs.primary_band is not None:
            band_rows.append(("Primary", bs.primary_band))
        for tb in bs.transition_bands:
            band_rows.append(("Transition / Alt", tb))
        table_heading = "### Matched Wind-Condition Rig & Trim Settings"
    else:
        for rb in bs.reference_bands:
            band_rows.append(("Reference", rb))
        table_heading = "### Quick-Tune Reference Settings (All Wind Bands)"

    if band_rows:
        lines.extend(
            [
                table_heading,
                "",
                "| Role | Band (Wind) | Hull / Suite | Rig Settings | Mainsail | Jib | Downwind | Crew Weight |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for role, band in band_rows:
            rng = _format_band_range(band.wind_min_kts, band.wind_max_kts)
            variant_lbl = f"{band.hull_variant} / {band.sail_suite}"
            lines.append(
                f"| {role} | **{band.band_name}** ({rng}) | {variant_lbl} | "
                f"{_format_rig_entries_md(band.rig_settings)} | "
                f"{_format_rig_entries_md(band.mainsail_setup)} | "
                f"{_format_rig_entries_md(band.jib_setup)} | "
                f"{_format_rig_entries_md(band.downwind_setup)} | "
                f"{band.crew_weight_placement or '—'} |"
            )
        lines.append("")

    if bs.matched_patterns:
        lines.extend(["### Matched Tuning Guide Pattern Adjustments", ""])
        for mp in bs.matched_patterns:
            src_txt = f" *({mp.source_section})*" if mp.source_section else ""
            lines.append(f"- **{mp.matched_rule_title}** (`{mp.detected_pattern}`){src_txt}")
            if mp.forecast_evidence:
                lines.append(f"  - *Forecast Evidence:* {mp.forecast_evidence}")
            for adj in mp.setup_adjustments:
                lines.append(f"  - {adj}")
        lines.append("")

    if bs.base_rig_setup:
        br = bs.base_rig_setup
        base_bits: list[str] = []
        if br.mast_butt:
            base_bits.append(f"**Mast Butt:** {br.mast_butt}")
        if br.j_measurement:
            base_bits.append(f"**J:** {br.j_measurement}")
        if br.forestay_length:
            base_bits.append(f"**Forestay:** {br.forestay_length}")
        if br.mast_rake:
            base_bits.append(f"**Rake:** {br.mast_rake}")
        if br.pre_bend:
            base_bits.append(f"**Pre-Bend:** {br.pre_bend}")
        if base_bits or br.base_shroud_settings or br.preparation_notes:
            lines.extend(["### Base Rig Reference", ""])
            if base_bits:
                lines.append("- " + " · ".join(base_bits))
            if br.base_shroud_settings:
                lines.append(f"- **Base Shroud Settings:** {_format_rig_entries_md(br.base_shroud_settings)}")
            for note in br.preparation_notes[:5]:
                lines.append(f"- {note}")
            lines.append("")

    return lines


_PLAN_GOAL_STATUS_LABELS = {
    "achieved": "Achieved",
    "partial": "Partial",
    "missed": "Missed",
    "unobserved": "Unobserved / Needs Debrief",
}


def _has_written_race_plan_content(briefing: RegattaBriefing) -> bool:
    if briefing.phase != "pre_day" or not briefing.strategic_considerations:
        return False
    sc = briefing.strategic_considerations
    return bool(sc.process_goals or sc.start_strategy or sc.beat_plan or sc.run_plan)


def _render_strategic_considerations_markdown(briefing: RegattaBriefing) -> list[str]:
    if briefing.phase != "pre_day" or not briefing.strategic_considerations:
        return []
    sc = briefing.strategic_considerations
    has_written_plan = bool(sc.start_strategy or sc.beat_plan or sc.run_plan)
    if not (
        sc.coach_overview
        or sc.process_goals
        or has_written_plan
        or sc.weather_strategy
        or sc.boats_to_watch
    ):
        return []

    lines: list[str] = ["## Strategic Considerations", ""]
    if sc.coach_overview:
        lines.extend([sc.coach_overview, ""])
    if sc.process_goals:
        lines.extend(["### Process Goals (How Today Will Be Measured)", ""])
        for idx, goal in enumerate(sc.process_goals, start=1):
            lines.append(f"{idx}. {goal}")
        lines.append("")
    if has_written_plan:
        lines.extend(["### Written Race Plan", ""])
        if sc.start_strategy:
            lines.extend(["#### Start Strategy", ""])
            for item in sc.start_strategy:
                lines.append(f"- {item}")
            lines.append("")
        if sc.beat_plan:
            lines.extend(["#### Beat Plan (Upwind)", ""])
            for item in sc.beat_plan:
                lines.append(f"- {item}")
            lines.append("")
        if sc.run_plan:
            lines.extend(["#### Run Plan (Downwind)", ""])
            for item in sc.run_plan:
                lines.append(f"- {item}")
            lines.append("")
    elif sc.weather_strategy:
        lines.extend(["### Weather & Tactical Strategy", ""])
        for item in sc.weather_strategy:
            lines.append(f"- {item}")
        lines.append("")
    if sc.boats_to_watch:
        lines.extend(["### Boats to Watch on the Water", ""])
        for btw in sc.boats_to_watch:
            cat_tag = f" *({btw.watch_category})*" if btw.watch_category else ""
            lines.append(f"- **{btw.boat_name}**{cat_tag}")
            if btw.standing_or_context:
                lines.append(f"  - *Context:* {btw.standing_or_context}")
            if btw.tactical_guidance:
                lines.append(f"  - *Coach Guidance:* {btw.tactical_guidance}")
        lines.append("")
    return lines


def _render_plan_execution_review_markdown(briefing: RegattaBriefing) -> list[str]:
    if (
        briefing.phase != "end_of_day"
        or not (briefing.boat_name_focus or "").strip()
        or not briefing.plan_execution_review
    ):
        return []
    rev = briefing.plan_execution_review
    if not (
        rev.overall_execution_summary
        or rev.start_execution
        or rev.beat_execution
        or rev.run_execution
        or rev.process_goal_checks
        or rev.carry_forward_focus
    ):
        return []

    lines: list[str] = ["## Plan Execution Review", ""]
    if rev.source_pre_day_file:
        pre_stem = Path(rev.source_pre_day_file).stem
        lines.append(
            f"- **Morning Written Race Plan:** [`{pre_stem}_race_plan.html`]({pre_stem}_race_plan.html) "
            f"([Pre-Day Briefing]({pre_stem}.html))"
        )
        lines.append("")
    if rev.overall_execution_summary:
        lines.extend([rev.overall_execution_summary, ""])
    if rev.process_goal_checks:
        lines.extend(
            [
                "### Process Goals Scorecard",
                "",
                "| Process Goal | Status | Coach Assessment |",
                "| --- | --- | --- |",
            ]
        )
        for chk in rev.process_goal_checks:
            status_lbl = _PLAN_GOAL_STATUS_LABELS.get(chk.status, chk.status)
            goal_cell = chk.goal.replace("|", "\\|")
            assess_cell = chk.assessment.replace("|", "\\|")
            lines.append(f"| {goal_cell} | **{status_lbl}** | {assess_cell} |")
        lines.append("")
    if rev.start_execution or rev.beat_execution or rev.run_execution:
        lines.extend(["### Execution vs. Plan", ""])
        if rev.start_execution:
            lines.extend(["#### Start Execution", "", rev.start_execution, ""])
        if rev.beat_execution:
            lines.extend(["#### Beat Execution", "", rev.beat_execution, ""])
        if rev.run_execution:
            lines.extend(["#### Run Execution", "", rev.run_execution, ""])
    if rev.carry_forward_focus:
        lines.extend(["### Carry-Forward Coaching Focus", ""])
        for item in rev.carry_forward_focus:
            lines.append(f"- {item}")
        lines.append("")
    return lines


def _has_race_telemetry_content(briefing: RegattaBriefing) -> bool:
    rt = briefing.race_telemetry
    return bool(briefing.phase == "end_of_day" and rt is not None and rt.races)


def _render_race_telemetry_markdown(
    briefing: RegattaBriefing,
    *,
    regatta_asset_prefix: str = "../",
) -> list[str]:
    rt = briefing.race_telemetry
    if not _has_race_telemetry_content(briefing) or rt is None:
        return []

    lines: list[str] = [f"## On-Water Race Telemetry ({rt.source_system})", ""]
    meta_bits = [
        f"**Races Tracked:** {len(rt.races)}",
        f"**Active Racing:** {rt.active_racing_min} min ({rt.racing_distance_nm:.2f} nm)",
        f"**Avg / Peak SOG:** {rt.overall_avg_sog_kts:.2f} / {rt.overall_max_sog_kts:.1f} kt",
        f"**Tacks & Gybes:** {rt.total_maneuvers}",
    ]
    if rt.avg_tack_speed_loss_kts is not None:
        meta_bits.append(f"**Avg Tack Loss:** {rt.avg_tack_speed_loss_kts:.2f} kt")
    if rt.peak_abs_drift_deg is not None:
        meta_bits.append(f"**Peak |Drift| (COG−HDG):** {rt.peak_abs_drift_deg:.1f}°")
    lines.append("- " + " · ".join(meta_bits))
    if rt.dock_breaks:
        brk_str = ", ".join(
            f"{b.start_local_label}–{b.end_local_label} ({b.duration_min} min)" for b in rt.dock_breaks
        )
        lines.append(f"- **Stationary / Dock Breaks Excluded:** {brk_str}")
    if rt.source_files:
        src_line = ", ".join(f"`{sf}`" for sf in rt.source_files)
        if rt.sidecar_used and rt.sidecar_file:
            src_line += f" (sidecar: `{rt.sidecar_file}`)"
        lines.append(f"- **Source Log:** {src_line}")
    lines.append("")

    if rt.headline_summary:
        lines.extend([rt.headline_summary, ""])
    if rt.execution_highlights:
        lines.extend(["### Execution Highlights Confirmed by Telemetry", ""])
        for item in rt.execution_highlights:
            lines.append(f"- {item}")
        lines.append("")
    if rt.coaching_observations:
        lines.extend(["### Quantified Coaching Observations", ""])
        for item in rt.coaching_observations:
            lines.append(f"- {item}")
        lines.append("")

    lines.extend(
        [
            "### Race-by-Race Telemetry Summary",
            "",
            "| Race | Course | Window | Dur | Distance (Rhumb) | Avg / Peak SOG | Avg |Heel| | Med |Drift| | Maneuvers |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for r in rt.races:
        course_txt = r.course_name or "—"
        if r.marks_sequence:
            course_txt += f" ({'→'.join(r.marks_sequence)})"
        dist_txt = f"{r.distance_sailed_nm:.2f} nm"
        if r.rhumb_distance_nm:
            dist_txt += f" ({r.rhumb_distance_nm:.2f})"
        drift_txt = f"{r.median_abs_drift_deg:.1f}°" if r.median_abs_drift_deg is not None else "—"
        lines.append(
            f"| **{r.race_label}** | {course_txt} | {r.start_local_label[:5]}–{r.finish_local_label[:5]} | "
            f"{r.duration_sec / 60.0:.1f}m | {dist_txt} | {r.avg_sog_kts:.2f} / {r.max_sog_kts:.1f} kt | "
            f"{r.avg_abs_heel_deg:.1f}° | {drift_txt} | {r.tacks_count}T / {r.gybes_count}G |"
        )
    lines.append("")

    for r in rt.races:
        heading_course = f" — {r.course_name}" if r.course_name else ""
        lines.extend([f"### {r.race_label}{heading_course} Details", ""])
        if r.track_map and r.track_map.image_path:
            img_href = resolve_regatta_relpath(r.track_map.image_path, regatta_asset_prefix)
            lines.extend([f"![{r.track_map.title}]({img_href})", ""])
        if r.start_metrics:
            sm = r.start_metrics
            start_line = (
                f"- **Start ({sm.local_start_label}):** {sm.sog_at_start_kts:.2f} kt at line → "
                f"{sm.sog_plus_30s_kts:.2f} kt at +30s ({sm.accel_30s_kts:+.2f} kt), HDG {sm.hdg_at_start:.0f}°T"
            )
            if sm.drift_at_start_deg is not None:
                start_line += f", drift {sm.drift_at_start_deg:+.1f}°"
            if sm.anomaly_flag:
                start_line += f" — **Alert:** {sm.anomaly_flag}"
            lines.extend([start_line, ""])
        if r.legs:
            lines.extend(
                [
                    "| Leg | Dur | Dist (Ratio) | Avg / P90 / Max SOG | Avg |Heel| | Med Drift | Maneuvers |",
                    "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            for l in r.legs:
                ratio_txt = f" ({l.distance_ratio:.2f}x)" if l.distance_ratio else ""
                d_txt = f"{l.median_drift_deg:+.1f}°" if l.median_drift_deg is not None else "—"
                lines.append(
                    f"| {l.leg_label} | {l.duration_sec / 60.0:.1f}m | {l.distance_sailed_nm:.2f} nm{ratio_txt} | "
                    f"{l.avg_sog_kts:.2f} / {l.p90_sog_kts:.1f} / {l.max_sog_kts:.1f} kt | "
                    f"{l.avg_abs_heel_deg:.1f}° | {d_txt} | {l.maneuvers_count} |"
                )
            lines.append("")
    return lines


def render_briefing_markdown(
    briefing: RegattaBriefing,
    *,
    regatta_asset_prefix: str = "../",
) -> str:
    """Render a RegattaBriefing into clean GitHub-Flavored Markdown."""
    phase_label = _PHASE_LABELS.get(briefing.phase, briefing.phase)
    venue = briefing.regatta_summary.venue
    if venue.latitude is not None and venue.longitude is not None:
        coords_str = f"`{venue.latitude:.5f}, {venue.longitude:.5f}` ({venue.coordinate_source})"
    else:
        coords_str = "Unresolved"

    lines: list[str] = [
        f"# {briefing.headline}",
        "",
        f"- **Regatta:** {briefing.regatta_name} (`{briefing.regatta_id}`, provider: `{briefing.provider}`)",
        f"- **Briefing Phase:** `{phase_label}`"
        + (
            f" — Day {briefing.day_number}"
            + (f" of {briefing.total_race_days}" if briefing.total_race_days else "")
            if briefing.day_number
            else ""
        ),
        f"- **Target Race Date:** `{briefing.target_date or 'All Regatta Dates'}`",
        f"- **Regatta Dates:** `{briefing.regatta_summary.start_date or 'TBD'}` to `{briefing.regatta_summary.end_date or 'TBD'}`",
        f"- **Venue:** {venue.venue_name}" + (f" ({venue.racing_area})" if venue.racing_area else ""),
        f"- **Coordinates (Lat, Lon):** {coords_str}",
        f"- **Timezone:** `{venue.timezone}`",
    ]
    nb_url = safe_notice_board_url(briefing)
    if nb_url:
        lines.append(f"- **Official Notice Board:** {nb_url}")
    lines.append(f"- **Generated At:** `{briefing.generated_at}`")
    if briefing.boat_class_focus:
        lines.append(f"- **Class Focus:** `{briefing.boat_class_focus}`")
    if briefing.boat_name_focus:
        lines.append(f"- **Boat Focus:** `{briefing.boat_name_focus}`")

    if briefing.phase == "end_of_day":
        lines.append("")
        # 1. Race Day Summary
        lines.extend(["## Race Day Summary", "", briefing.executive_summary, ""])
        # 2. Standings & Race Results Recap
        lines.extend(_render_results_recap_markdown(briefing))
        # 3. Plan Execution Review (measuring the day against Day N's morning written race plan)
        lines.extend(_render_plan_execution_review_markdown(briefing))
        # 3b. On-Water Race Telemetry (Vakaros GPS/IMU metrics & track analysis)
        lines.extend(_render_race_telemetry_markdown(briefing, regatta_asset_prefix=regatta_asset_prefix))
        # 4. Competitor Feedback & On-Water Debrief
        if briefing.competitor_feedback:
            lines.extend(
                _render_competitor_feedback_overview_markdown(
                    briefing,
                    include_notes=False,
                    regatta_asset_prefix=regatta_asset_prefix,
                )
            )
            # 4. Competitor Debrief Notes
            lines.extend(
                _render_competitor_debrief_notes_markdown(
                    briefing,
                    heading_level="##",
                    regatta_asset_prefix=regatta_asset_prefix,
                )
            )
        # 5. Next-Day Preview & Lookahead (+ optional weather / tide lookaheads)
        if briefing.next_day_preview:
            lines.extend(["## Next-Day Preview & Lookahead", "", briefing.next_day_preview, ""])
        lines.extend(_render_weather_markdown(briefing))
        lines.extend(_render_tidal_markdown(briefing, regatta_asset_prefix=regatta_asset_prefix))
        # 6. Post-Race Deadlines & Filing Windows (+ active amendment alerts)
        if briefing.post_race_deadlines:
            lines.extend(["## Post-Race Deadlines & Filing Windows", ""])
            for d in briefing.post_race_deadlines:
                lines.append(f"- {d}")
            lines.append("")
        if briefing.next_day_logistics.amendment_alerts:
            lines.extend(["## Active Amendment Alerts", ""])
            for a in briefing.next_day_logistics.amendment_alerts:
                lines.append(f"- {a}")
            lines.append("")
        # 7. Racer Action Checklist
        if briefing.action_items:
            lines.extend(["## Racer Action Checklist", ""])
            for item in briefing.action_items:
                lines.append(f"- [ ] {item}")
            lines.append("")
        # 8. Multi-Day Racing Schedule
        lines.extend(_render_schedule_markdown(briefing, heading="## Multi-Day Racing Schedule"))

        if briefing.data_warnings:
            lines.extend(["## Data Warnings", ""])
            for w in briefing.data_warnings:
                lines.append(f"- {w}")
            lines.append("")

        if briefing.sources_used:
            lines.extend(["## Sources", ""])
            for s in briefing.sources_used:
                lines.append(f"- {s}")
            lines.append("")

        return "\n".join(lines).rstrip() + "\n"

    summary_heading = "Regatta Summary" if briefing.phase == "pre_regatta" else "Race Day Summary"
    lines.extend(["", f"## {summary_heading}", "", briefing.executive_summary, ""])

    if briefing.data_warnings:
        lines.extend(["## Data Warnings", ""])
        for w in briefing.data_warnings:
            lines.append(f"- {w}")
        lines.append("")

    if briefing.post_race_deadlines:
        lines.extend(["## Post-Race Deadlines", ""])
        for d in briefing.post_race_deadlines:
            lines.append(f"- {d}")
        lines.append("")

    if briefing.next_day_logistics.amendment_alerts:
        lines.extend(["## Active Amendment Alerts", ""])
        for a in briefing.next_day_logistics.amendment_alerts:
            lines.append(f"- {a}")
        lines.append("")

    lines.extend(_render_weather_markdown(briefing))
    lines.extend(_render_daily_weather_markdown(briefing))
    lines.extend(_render_tidal_markdown(briefing, regatta_asset_prefix=regatta_asset_prefix))
    lines.extend(_render_boat_setup_markdown(briefing))
    lines.extend(_render_strategic_considerations_markdown(briefing))

    if briefing.action_items:
        lines.extend(["## Racer Action Checklist", ""])
        for item in briefing.action_items:
            lines.append(f"- [ ] {item}")
        lines.append("")

    if (
        briefing.phase == "pre_regatta"
        and briefing.fleet_summary
        and (
            briefing.fleet_summary.entered_boats
            or briefing.fleet_summary.fleet_overview
            or briefing.fleet_summary.total_boats_entered
        )
    ):
        fs = briefing.fleet_summary
        lines.extend(
            [
                f"## Entered Fleet Summary — {fs.class_name}",
                "",
                f"- **Boats Entered:** {fs.total_boats_entered}",
            ]
        )
        if fs.start_sequence_note:
            lines.append(f"- **Starting Sequence:** {fs.start_sequence_note}")
        if fs.fleet_overview:
            lines.extend(["", fs.fleet_overview])
        if fs.entered_boats:
            lines.extend(["", "### Boats Entered", ""])
            for boat in fs.entered_boats:
                lines.append(f"- {boat}")
        lines.append("")

    if briefing.phase == "pre_day" and (briefing.previous_day_summary or briefing.results_recap):
        lines.extend(["## Previous Day Summary", ""])
        if briefing.previous_day_summary:
            lines.extend([briefing.previous_day_summary, ""])
        for div in briefing.results_recap:
            lines.append(f"### {div.division} Entering Standings ({div.boats_count} boats, {div.races_completed} race(s))")
            if div.highlighted_boat_summary:
                lines.append(f"- **Target Boat:** {div.highlighted_boat_summary}")
            for b in div.top_boats:
                lines.append(f"- {b}")
            if div.key_takeaways:
                lines.append(f"- *Takeaway:* {div.key_takeaways}")
            lines.append("")

    if briefing.phase == "pre_day" and briefing.competitor_feedback:
        lines.extend(
            _render_competitor_feedback_overview_markdown(
                briefing,
                include_notes=True,
                regatta_asset_prefix=regatta_asset_prefix,
            )
        )

    if (
        briefing.course_info
        and (
            briefing.course_info.marks_list
            or briefing.course_info.course_descriptions
            or briefing.course_info.diagram_images
            or briefing.course_info.course_selection_procedure
        )
    ):
        ci = briefing.course_info
        lines.extend(["## Course, Marks & Diagrams", ""])
        if ci.course_area:
            lines.append(f"- **Racing / Course Area:** {ci.course_area}")
        if ci.course_selection_procedure:
            lines.append(f"- **Course Announcement:** {ci.course_selection_procedure}")
        if ci.marks_list:
            lines.extend(
                [
                    "",
                    "### Marks Used",
                    "",
                    "| Mark | Description | Location / Coordinates | Rounding / Notes |",
                    "| --- | --- | --- | --- |",
                ]
            )
            for m in ci.marks_list:
                lines.append(
                    f"| {m.mark_id} | {m.description} | {m.location_or_coordinates} | {m.rounding_note} |"
                )
        if ci.course_descriptions:
            lines.extend(["", "### Course Configurations", ""])
            for desc in ci.course_descriptions:
                lines.append(f"- {desc}")
        if ci.diagram_images:
            lines.extend(["", "### Course Diagrams", ""])
            for diag in ci.diagram_images:
                diag_path = resolve_regatta_relpath(diag.image_path, regatta_asset_prefix)
                lines.append(f"#### {diag.title}")
                lines.append(f"![{diag.title}]({diag_path})")
                if diag.caption:
                    lines.append(f"*{diag.caption}*")
                lines.append("")
        lines.append("")

    lines.extend(_render_schedule_markdown(briefing))

    lines.extend(["## Race Logistics", ""])
    logistics_sections = [
        ("VHF & Communications", briefing.next_day_logistics.vhf_channels),
        ("Check-In, Signals & Start Sequence", briefing.next_day_logistics.check_in_and_signals),
        ("Safety, PFD & Crew Rules", briefing.next_day_logistics.safety_and_equipment),
        ("Courses, Marks & Finish", briefing.next_day_logistics.course_and_marks),
        ("Time Limits & Scoring Windows", briefing.next_day_logistics.time_limits),
        ("Docking, Lunch & Shore Logistics", briefing.next_day_logistics.docking_parking_and_social),
        ("Penalties & Protests", briefing.next_day_logistics.penalties_and_protests),
    ]
    for title, items in logistics_sections:
        if items:
            lines.append(f"### {title}")
            for it in items:
                lines.append(f"- {it}")
            lines.append("")

    if briefing.regatta_summary.scoring_and_discards:
        lines.extend(["### Scoring & Throwouts", briefing.regatta_summary.scoring_and_discards, ""])

    if briefing.phase != "pre_day" and briefing.results_recap:
        lines.extend(_render_results_recap_markdown(briefing))

    if briefing.next_day_preview:
        lines.extend(["## Next-Day Preview", "", briefing.next_day_preview, ""])

    if briefing.sources_used:
        lines.extend(["## Sources", ""])
        for s in briefing.sources_used:
            lines.append(f"- {s}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _has_course_content(briefing: RegattaBriefing) -> bool:
    ci = briefing.course_info
    return bool(
        ci
        and (
            ci.marks_list
            or ci.course_descriptions
            or ci.diagram_images
            or ci.course_selection_procedure
        )
    )


def compute_course_fingerprint(briefing: RegattaBriefing) -> str:
    """Compute a deterministic SHA-256 fingerprint of course marks, diagrams, and amendments."""
    payload = {
        "course_info": briefing.course_info.model_dump() if briefing.course_info else None,
        "amendment_alerts": list(briefing.next_day_logistics.amendment_alerts),
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _read_existing_course_fingerprint(course_page_path: Path) -> str | None:
    if not course_page_path.exists():
        return None
    try:
        head = course_page_path.read_text(encoding="utf-8", errors="replace")[:512]
        m = _COURSE_FINGERPRINT_RE.search(head)
        return m.group(1) if m else None
    except Exception:
        return None


def render_course_diagrams_html(
    briefing: RegattaBriefing,
    *,
    default_back_href: str = "index.html",
    course_fingerprint: str | None = None,
) -> str:
    """Render standalone Page 2 HTML containing Course, Marks & Diagrams."""
    env = _jinja_env()
    template = env.get_template("courses_marks.html.j2")
    fp = course_fingerprint or compute_course_fingerprint(briefing)
    return template.render(
        briefing=briefing,
        default_back_href=default_back_href,
        course_fingerprint=fp,
    )


def write_course_diagrams_page(
    briefing: RegattaBriefing,
    briefings_dir: Path,
    *,
    default_back_href: str = "index.html",
    force: bool = False,
) -> tuple[Path | None, bool]:
    """Write or reuse the shared regatta Course, Marks & Diagrams Page 2 HTML.

    Returns (path_or_none, reused). Reuses the existing HTML file untouched whenever
    its embedded course/amendment fingerprint matches the current briefing.
    """
    briefings_dir.mkdir(parents=True, exist_ok=True)
    course_path = briefings_dir / COURSE_PAGE_FILENAME

    if not _has_course_content(briefing):
        return (course_path, True) if course_path.exists() else (None, False)

    fp = compute_course_fingerprint(briefing)
    if not force and _read_existing_course_fingerprint(course_path) == fp:
        return course_path, True

    html = render_course_diagrams_html(
        briefing,
        default_back_href=default_back_href,
        course_fingerprint=fp,
    )
    course_path.write_text(html, encoding="utf-8")
    return course_path, False


def _quick_tune_reference_bands(briefing: RegattaBriefing) -> list:
    bs = briefing.boat_setup_briefing
    if not bs:
        return []
    if bs.reference_bands:
        return list(bs.reference_bands)
    fallback: list = []
    if bs.primary_band is not None:
        fallback.append(bs.primary_band)
    fallback.extend(bs.transition_bands)
    return fallback


def _has_quick_tune_content(briefing: RegattaBriefing) -> bool:
    bs = briefing.boat_setup_briefing
    if not bs:
        return False
    if _quick_tune_reference_bands(briefing):
        return True
    br = bs.base_rig_setup
    return bool(
        br
        and (
            br.mast_butt
            or br.j_measurement
            or br.forestay_length
            or br.mast_rake
            or br.pre_bend
            or br.base_shroud_settings
            or br.preparation_notes
        )
    )


def _extract_sail_batten_summary(band: object, recommended_sails: list) -> str:
    b_min = float(getattr(band, "wind_min_kts", 0.0))
    b_max_raw = getattr(band, "wind_max_kts", None)
    b_max = float("inf") if b_max_raw is None else float(b_max_raw)
    band_suite = str(getattr(band, "sail_suite", "") or "").strip()
    band_suite_norm = re.sub(r"[^a-z0-9]+", "", band_suite.lower())

    matched_rules: list = []
    for sr in recommended_sails or []:
        s_min = float(getattr(sr, "wind_min_kts", 0.0))
        s_max_raw = getattr(sr, "wind_max_kts", None)
        s_max = float("inf") if s_max_raw is None else float(s_max_raw)
        # Strict interior overlap avoids boundary bleed (e.g., 0-10 kt vs 10-20 kt)
        if b_min == b_max or s_min == s_max:
            overlaps = b_min <= s_max and s_min <= b_max
        else:
            overlaps = b_min < s_max and s_min < b_max
        if not overlaps:
            continue
        matched_rules.append(sr)

    # If the band specifies a specific sail suite (e.g., AP Sails vs Heavy Air Sails), prefer matching rules
    if matched_rules and band_suite_norm and band_suite_norm not in ("all", "any", "default", "standard", "both"):
        suite_specific = [
            sr
            for sr in matched_rules
            if band_suite_norm in re.sub(r"[^a-z0-9]+", "", str(sr.sail_or_suite).lower())
            or re.sub(r"[^a-z0-9]+", "", str(sr.sail_or_suite).lower()) in band_suite_norm
        ]
        if suite_specific:
            matched_rules = suite_specific

    if matched_rules:
        parts: list[str] = []
        for sr in matched_rules:
            rng = _format_band_range(float(sr.wind_min_kts), sr.wind_max_kts)
            note = sr.notes or sr.conditions
            parts.append(f"{sr.sail_or_suite} ({rng})" + (f" — {note}" if note else ""))
        return " · ".join(parts)

    # Fallback: check mainsail_setup for a batten entry or report sail_suite
    main_entries = list(getattr(band, "mainsail_setup", None) or [])
    batten_entries = [e for e in main_entries if "batten" in (e.control or "").lower()]
    if batten_entries:
        e = batten_entries[0]
        return f"{e.control}: {e.setting}" + (f" ({e.notes})" if e.notes else "")
    if band_suite and band_suite.lower() != "all":
        return band_suite
    return "Standard class sails (see full table)"


def _extract_shroud_summary(band: object) -> str:
    rig_entries = list(getattr(band, "rig_settings", None) or [])
    if not rig_entries:
        return "See full table"
    shroud_keywords = ("upper", "cap", "v1", "inter", "d2", "lower", "d1", "shroud", "headstay")
    preferred = [
        e for e in rig_entries if any(kw in (e.control or "").lower() for kw in shroud_keywords)
    ]
    chosen = preferred or rig_entries
    return " · ".join(f"{e.control}: {e.setting}" for e in chosen)


def _extract_halyard_summary(band: object) -> str:
    main_entries = list(getattr(band, "mainsail_setup", None) or [])
    jib_entries = list(getattr(band, "jib_setup", None) or [])
    parts: list[str] = []
    for prefix, entries in (("Main", main_entries), ("Jib", jib_entries)):
        matched = [
            e
            for e in entries
            if any(kw in (e.control or "").lower() for kw in ("halyard", "luff"))
        ]
        if matched:
            e = matched[0]
            parts.append(f"{prefix}: {e.setting}")
    return " · ".join(parts) if parts else "See full table"


def _extract_tack_line_summary(band: object) -> str:
    downwind_entries = list(getattr(band, "downwind_setup", None) or [])
    if not downwind_entries:
        return "See full table"
    matched = [
        e
        for e in downwind_entries
        if any(kw in (e.control or "").lower() for kw in ("tack", "pole", "sprit"))
    ]
    if matched:
        return " · ".join(f"{e.control}: {e.setting}" for e in matched)
    return "See full table"


def _describe_band_match_reason(
    role: str,
    band: object,
    briefing: RegattaBriefing,
) -> str:
    bs = briefing.boat_setup_briefing
    wa = bs.wind_analysis if bs else None
    b_min = float(getattr(band, "wind_min_kts", 0.0))
    b_max = getattr(band, "wind_max_kts", None)
    b_range = _format_band_range(b_min, b_max)

    if wa is None or not wa.forecast_available:
        return f"Reference band ({b_range})"

    s_min = wa.sustained_min_kts if wa.sustained_min_kts is not None else 0.0
    s_max = wa.sustained_max_kts if wa.sustained_max_kts is not None else s_min
    g_max = wa.gust_max_kts if wa.gust_max_kts is not None else s_max
    warn_kts = wa.first_warning_wind_kts if wa.first_warning_wind_kts is not None else wa.sustained_avg_kts

    if role == "Primary":
        warn_part = f"first-warning wind ({warn_kts:.1f} kt)" if warn_kts is not None else "dominant wind"
        return f"Primary dock-out tune — matches {warn_part} within {s_min:.1f}–{s_max:.1f} kt sustained forecast"

    # Transition / Alt band explanation
    pb = bs.primary_band if bs else None
    same_wind_as_primary = (
        pb is not None
        and float(pb.wind_min_kts) == b_min
        and pb.wind_max_kts == b_max
    )
    if same_wind_as_primary:
        return f"Alternate hull/sail variant matching forecast wind ({s_min:.1f}–{s_max:.1f} kt)"

    if b_max is not None and b_max < s_min:
        return f"Lull / lighter-air fallback — lower end of forecast ({s_min:.1f} kt)"

    return f"Sustained wind transition — forecast ({s_min:.1f}–{s_max:.1f} kt) spans into {b_range} band"


def summarize_matched_wind_bands(
    briefing: RegattaBriefing,
    *,
    quick_tune_page_href: str | None = None,
    stem: str = "",
) -> list[dict[str, str]]:
    """Build concise Page 1 summary cards for each matched wind band with direct anchor links."""
    bs = briefing.boat_setup_briefing
    if not bs or not bs.forecast_matched:
        return []

    band_pairs: list[tuple[str, object]] = []
    if bs.primary_band is not None:
        band_pairs.append(("Primary", bs.primary_band))
    for tb in bs.transition_bands:
        band_pairs.append(("Transition / Alt", tb))

    summaries: list[dict[str, str]] = []
    for role, band in band_pairs:
        anchor = quick_tune_band_anchor_id(band)
        href = ""
        if quick_tune_page_href:
            from_q = f"?from={stem}.html" if stem else ""
            href = f"{quick_tune_page_href}{from_q}#{anchor}"
        summaries.append(
            {
                "role": role,
                "band_name": str(getattr(band, "band_name", "")),
                "wind_range": _format_band_range(
                    float(getattr(band, "wind_min_kts", 0.0)),
                    getattr(band, "wind_max_kts", None),
                ),
                "hull_suite": f"{getattr(band, 'hull_variant', 'All')} / {getattr(band, 'sail_suite', 'All')}",
                "match_reason": _describe_band_match_reason(role, band, briefing),
                "sail_and_batten": _extract_sail_batten_summary(band, bs.recommended_sails),
                "shroud_settings": _extract_shroud_summary(band),
                "halyard_recommendation": _extract_halyard_summary(band),
                "tack_line_settings": _extract_tack_line_summary(band),
                "crew_weight": str(getattr(band, "crew_weight_placement", "") or "See full table"),
                "anchor_id": anchor,
                "table_href": href,
            }
        )
    return summaries


def compute_quick_tune_fingerprint(briefing: RegattaBriefing) -> str:
    """Compute a deterministic SHA-256 fingerprint of static Quick-Tune Reference content.

    Excludes day-specific forecast fields so `quick_tune_reference.html` is reused untouched
    across race days unless the boat configuration or tuning guide PDF changes.
    """
    bs = briefing.boat_setup_briefing
    bands = _quick_tune_reference_bands(briefing)
    payload = {
        "template_version": 2,
        "boat_name": bs.boat_name if bs else "",
        "boat_class": bs.boat_class if bs else "",
        "sail_number": bs.sail_number if bs else "",
        "tuning_guide_title": bs.tuning_guide_title if bs else "",
        "sailmaker": bs.sailmaker if bs else "",
        "hull_variant_selected": bs.hull_variant_selected if bs else "",
        "rig_gauge_type": bs.rig_gauge_type if bs else "",
        "source_pdf": bs.source_pdf if bs else "",
        "custom_notes": bs.custom_notes if bs else "",
        "base_rig_setup": bs.base_rig_setup.model_dump() if (bs and bs.base_rig_setup) else None,
        "reference_bands": [b.model_dump() for b in bands],
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _read_existing_quick_tune_fingerprint(page_path: Path) -> str | None:
    if not page_path.exists():
        return None
    try:
        head = page_path.read_text(encoding="utf-8", errors="replace")[:512]
        m = _QUICK_TUNE_FINGERPRINT_RE.search(head)
        return m.group(1) if m else None
    except Exception:
        return None


def render_quick_tune_reference_html(
    briefing: RegattaBriefing,
    *,
    default_back_href: str = "index.html",
    course_page_href: str | None = None,
    quick_tune_fingerprint: str | None = None,
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
    boat_subpath_prefix: str = "",
) -> str:
    """Render standalone HTML page containing Base Rig Setup and Quick-Tune Reference Settings."""
    env = _jinja_env()
    template = env.get_template("quick_tune_reference.html.j2")
    fp = quick_tune_fingerprint or compute_quick_tune_fingerprint(briefing)
    return template.render(
        briefing=briefing,
        bs=briefing.boat_setup_briefing,
        bands=_quick_tune_reference_bands(briefing),
        default_back_href=default_back_href,
        course_page_href=course_page_href,
        quick_tune_fingerprint=fp,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
        boat_subpath_prefix=boat_subpath_prefix,
    )


def write_quick_tune_reference_page(
    briefing: RegattaBriefing,
    briefings_dir: Path,
    *,
    default_back_href: str = "index.html",
    course_page_href: str | None = None,
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
    boat_subpath_prefix: str = "",
    force: bool = False,
) -> tuple[Path | None, bool]:
    """Write or reuse the Quick-Tune Reference Settings HTML page.

    Returns `(path_or_none, reused)`. Reuses the existing HTML file untouched whenever its
    embedded static tuning-guide fingerprint matches the current briefing.
    """
    briefings_dir.mkdir(parents=True, exist_ok=True)
    qt_path = briefings_dir / QUICK_TUNE_PAGE_FILENAME

    if not _has_quick_tune_content(briefing):
        return (qt_path, True) if qt_path.exists() else (None, False)

    fp = compute_quick_tune_fingerprint(briefing)
    if not force and _read_existing_quick_tune_fingerprint(qt_path) == fp:
        return qt_path, True

    html = render_quick_tune_reference_html(
        briefing,
        default_back_href=default_back_href,
        course_page_href=course_page_href,
        quick_tune_fingerprint=fp,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
        boat_subpath_prefix=boat_subpath_prefix,
    )
    qt_path.write_text(html, encoding="utf-8")
    return qt_path, False


def forecast_timeline_filename(stem: str) -> str:
    """Return the per-briefing filename for the Forecast Timeline detail page."""
    return f"{stem}_forecast_timeline.html"


def _has_forecast_timeline_content(briefing: RegattaBriefing) -> bool:
    wb = briefing.weather_briefing
    return bool(wb and wb.timeline)


def _parse_hhmm_minutes(label: str | None) -> int | None:
    if not label:
        return None
    m = re.search(r"\b(\d{1,2}):(\d{2})\b", label)
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh * 60 + mm
    return None


def build_wind_trend_chart_data(wb: object) -> dict | None:
    """Build pre-computed SVG geometry for the Wind Speed & Direction trend chart.

    Produces a self-contained, offline-friendly dual-panel SVG layout (top: sustained wind
    and gusts in knots; middle: directional wind arrows; bottom: unwrapped wind direction
    in degrees true) sharing a synchronized local-time X-axis.
    """
    timeline = list(getattr(wb, "timeline", None) or [])
    if not timeline:
        return None

    width = 960.0
    height = 436.0
    pad_left = 74.0
    pad_right = 24.0
    plot_width = width - pad_left - pad_right

    speed_top = 30.0
    speed_height = 166.0
    speed_bottom = speed_top + speed_height  # 196.0

    arrow_band_top = 204.0
    arrow_band_height = 30.0
    arrow_y = arrow_band_top + arrow_band_height / 2.0  # 219.0

    dir_top = 252.0
    dir_height = 138.0
    dir_bottom = dir_top + dir_height  # 390.0

    n = len(timeline)

    def _x_for_idx(idx: float) -> float:
        if n <= 1:
            return pad_left + plot_width / 2.0
        return pad_left + (idx / (n - 1)) * plot_width

    # --- Speed Y-axis scaling ---
    all_speeds = [float(s.wind_speed_kts) for s in timeline]
    gust_values = [float(s.wind_gust_kts) for s in timeline if s.wind_gust_kts is not None]
    max_raw_speed = max(all_speeds + gust_values, default=10.0)
    if max_raw_speed <= 25.0:
        speed_step = 5.0
    elif max_raw_speed <= 60.0:
        speed_step = 10.0
    else:
        speed_step = 15.0
    speed_max = max(speed_step * 2.0, math.ceil((max_raw_speed + 1.0) / speed_step) * speed_step)

    def _y_for_speed(kts: float) -> float:
        ratio = max(0.0, min(1.0, kts / speed_max))
        return speed_bottom - ratio * speed_height

    speed_ticks: list[dict] = []
    tick_val = 0.0
    while tick_val <= speed_max + 1e-6:
        speed_ticks.append(
            {
                "value": int(round(tick_val)),
                "label": f"{int(round(tick_val))} kt",
                "y": round(_y_for_speed(tick_val), 2),
            }
        )
        tick_val += speed_step

    # --- Unwrapped Wind Direction Y-axis scaling (handles 0/360 wrap cleanly) ---
    raw_degs = [float(int(s.wind_deg) % 360) for s in timeline]
    unwrapped: list[float] = [raw_degs[0]]
    for deg in raw_degs[1:]:
        prev = unwrapped[-1]
        delta = ((deg - prev + 180.0) % 360.0) - 180.0
        unwrapped.append(prev + delta)

    d_min = min(unwrapped)
    d_max = max(unwrapped)
    span = d_max - d_min
    if span <= 45.0:
        dir_step = 10.0
    elif span <= 90.0:
        dir_step = 15.0
    elif span <= 180.0:
        dir_step = 30.0
    else:
        dir_step = 45.0

    min_display_span = dir_step * 3.0
    if span < min_display_span:
        mid = (d_min + d_max) / 2.0
        d_min = mid - min_display_span / 2.0
        d_max = mid + min_display_span / 2.0

    dir_domain_min = math.floor(d_min / dir_step) * dir_step
    dir_domain_max = math.ceil(d_max / dir_step) * dir_step
    if dir_domain_max - dir_domain_min < dir_step:
        dir_domain_max = dir_domain_min + dir_step

    def _y_for_dir(val: float) -> float:
        ratio = (val - dir_domain_min) / (dir_domain_max - dir_domain_min)
        return dir_bottom - ratio * dir_height

    dir_ticks: list[dict] = []
    d_tick = dir_domain_min
    while d_tick <= dir_domain_max + 1e-6:
        norm_deg = int(round(d_tick)) % 360
        dir_ticks.append(
            {
                "deg": norm_deg,
                "label": f"{norm_deg:03d}° {_degrees_to_cardinal(norm_deg)}",
                "y": round(_y_for_dir(d_tick), 2),
            }
        )
        d_tick += dir_step

    # --- Per-step point geometry ---
    arrow_stride = 1 if n <= 15 else max(2, math.ceil(n / 15))
    points: list[dict] = []
    sustained_coords: list[str] = []
    dir_coords: list[str] = []
    gust_segments: list[list[tuple[float, float]]] = []
    current_gust_seg: list[tuple[float, float]] = []
    band_segments: list[tuple[list[tuple[float, float]], list[tuple[float, float]]]] = []
    cur_band_gust: list[tuple[float, float]] = []
    cur_band_sust: list[tuple[float, float]] = []

    col_width = plot_width / max(n, 1)
    for i, step in enumerate(timeline):
        x = round(_x_for_idx(i), 2)
        sy = round(_y_for_speed(float(step.wind_speed_kts)), 2)
        gy = round(_y_for_speed(float(step.wind_gust_kts)), 2) if step.wind_gust_kts is not None else None
        dy = round(_y_for_dir(unwrapped[i]), 2)

        sustained_coords.append(f"{x},{sy}")
        dir_coords.append(f"{x},{dy}")

        if gy is not None:
            current_gust_seg.append((x, gy))
            cur_band_gust.append((x, gy))
            cur_band_sust.append((x, sy))
        else:
            if current_gust_seg:
                gust_segments.append(current_gust_seg)
                current_gust_seg = []
            if len(cur_band_gust) >= 2:
                band_segments.append((cur_band_gust, cur_band_sust))
            cur_band_gust = []
            cur_band_sust = []

        short_time = (step.local_time_label or "").split()[0]
        show_arrow = (i % arrow_stride == 0) or (i == n - 1 and (n - 1) % arrow_stride >= arrow_stride // 2)
        points.append(
            {
                "index": i,
                "x": x,
                "speed_y": sy,
                "gust_y": gy,
                "dir_y": dy,
                "time_label": step.local_time_label,
                "short_time": short_time,
                "speed_kts": round(float(step.wind_speed_kts), 1),
                "gust_kts": round(float(step.wind_gust_kts), 1) if step.wind_gust_kts is not None else None,
                "wind_deg": int(step.wind_deg) % 360,
                "wind_cardinal": step.wind_cardinal or _degrees_to_cardinal(int(step.wind_deg) % 360),
                "arrow_rotate": (int(step.wind_deg) + 180) % 360,
                "show_arrow": show_arrow,
                "has_alert": bool(step.alert_ids),
                "hit_x": round(max(pad_left, x - col_width / 2.0), 2),
                "hit_w": round(col_width, 2),
            }
        )

    if current_gust_seg:
        gust_segments.append(current_gust_seg)
    if len(cur_band_gust) >= 2:
        band_segments.append((cur_band_gust, cur_band_sust))

    sustained_line = " ".join(sustained_coords)
    sustained_area = ""
    if len(points) >= 2:
        sustained_area = (
            f"{points[0]['x']},{speed_bottom} "
            + sustained_line
            + f" {points[-1]['x']},{speed_bottom}"
        )

    gust_polylines = [
        " ".join(f"{x},{y}" for x, y in seg)
        for seg in gust_segments
        if len(seg) >= 2
    ]
    gust_band_polygons = [
        " ".join(f"{x},{y}" for x, y in g_pts)
        + " "
        + " ".join(f"{x},{y}" for x, y in reversed(s_pts))
        for g_pts, s_pts in band_segments
    ]
    dir_line = " ".join(dir_coords)

    # --- X-axis time ticks (prefer on-the-hour marks when dense) ---
    x_ticks: list[dict] = []
    if n <= 9:
        tick_indices = list(range(n))
    else:
        hourly_indices = [i for i, p in enumerate(points) if p["short_time"].endswith(":00")]
        if len(hourly_indices) >= 2:
            tick_indices = hourly_indices
        else:
            stride = max(1, math.ceil(n / 8))
            tick_indices = list(range(0, n, stride))
            if tick_indices[-1] != n - 1:
                tick_indices.append(n - 1)
    for idx in tick_indices:
        x_ticks.append({"x": points[idx]["x"], "label": points[idx]["short_time"]})

    # --- First Warning vertical marker (exact match or interpolated between steps) ---
    first_warning_marker: dict | None = None
    warn_str = getattr(wb, "first_warning_time", "") or ""
    warn_mins = _parse_hhmm_minutes(warn_str)
    if warn_mins is not None:
        step_mins = [_parse_hhmm_minutes(p["time_label"]) for p in points]
        exact_idx = next((i for i, m in enumerate(step_mins) if m == warn_mins), None)
        warn_x: float | None = None
        if exact_idx is not None:
            warn_x = points[exact_idx]["x"]
        else:
            for i in range(n - 1):
                m0, m1 = step_mins[i], step_mins[i + 1]
                if m0 is not None and m1 is not None and m0 < warn_mins < m1:
                    frac = (warn_mins - m0) / (m1 - m0)
                    warn_x = round(_x_for_idx(i + frac), 2)
                    break
        if warn_x is not None:
            # Keep pill inside chart bounds
            pill_x = max(pad_left + 44.0, min(width - pad_right - 44.0, warn_x))
            first_warning_marker = {
                "x": warn_x,
                "pill_x": round(pill_x, 2),
                "label": f"1st Warning ({warn_str.split()[0]})",
            }

    return {
        "width": int(width),
        "height": int(height),
        "pad_left": pad_left,
        "pad_right": pad_right,
        "plot_right": width - pad_right,
        "speed_top": speed_top,
        "speed_bottom": speed_bottom,
        "arrow_band_top": arrow_band_top,
        "arrow_band_height": arrow_band_height,
        "arrow_y": arrow_y,
        "dir_top": dir_top,
        "dir_bottom": dir_bottom,
        "speed_ticks": speed_ticks,
        "dir_ticks": dir_ticks,
        "x_ticks": x_ticks,
        "points": points,
        "sustained_line": sustained_line,
        "sustained_area": sustained_area,
        "gust_polylines": gust_polylines,
        "gust_band_polygons": gust_band_polygons,
        "has_gusts": bool(gust_values),
        "dir_line": dir_line,
        "first_warning": first_warning_marker,
    }


def render_forecast_timeline_html(
    briefing: RegattaBriefing,
    *,
    default_back_href: str = "index.html",
    course_page_href: str | None = None,
    tides_currents_page_href: str | None = None,
    quick_tune_page_href: str | None = None,
    tuning_patterns_page_href: str | None = None,
    race_plan_page_href: str | None = None,
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
    boat_subpath_prefix: str = "",
) -> str:
    """Render standalone HTML page containing the 15-Minute / 1-Hour Forecast Timeline table."""
    env = _jinja_env()
    template = env.get_template("forecast_timeline.html.j2")
    wind_chart = build_wind_trend_chart_data(briefing.weather_briefing)
    return template.render(
        briefing=briefing,
        wb=briefing.weather_briefing,
        wind_chart=wind_chart,
        default_back_href=default_back_href,
        course_page_href=course_page_href,
        tides_currents_page_href=tides_currents_page_href,
        quick_tune_page_href=quick_tune_page_href,
        tuning_patterns_page_href=tuning_patterns_page_href,
        race_plan_page_href=race_plan_page_href,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
        boat_subpath_prefix=boat_subpath_prefix,
    )


def write_forecast_timeline_page(
    briefing: RegattaBriefing,
    briefings_dir: Path,
    *,
    stem: str,
    course_page_href: str | None = None,
    tides_currents_page_href: str | None = None,
    quick_tune_page_href: str | None = None,
    tuning_patterns_page_href: str | None = None,
    race_plan_page_href: str | None = None,
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
    boat_subpath_prefix: str = "",
) -> Path | None:
    """Write the per-briefing Forecast Timeline detail HTML page."""
    if not _has_forecast_timeline_content(briefing):
        return None
    briefings_dir.mkdir(parents=True, exist_ok=True)
    ft_path = briefings_dir / forecast_timeline_filename(stem)
    html = render_forecast_timeline_html(
        briefing,
        default_back_href=f"{stem}.html",
        course_page_href=course_page_href,
        tides_currents_page_href=tides_currents_page_href,
        quick_tune_page_href=quick_tune_page_href,
        tuning_patterns_page_href=tuning_patterns_page_href,
        race_plan_page_href=race_plan_page_href,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
        boat_subpath_prefix=boat_subpath_prefix,
    )
    ft_path.write_text(html, encoding="utf-8")
    return ft_path


def tides_currents_filename(stem: str) -> str:
    """Return the per-briefing filename for the Tides & Currents tabular detail page."""
    return f"{stem}_tides_currents.html"


def _has_tides_currents_tables(briefing: RegattaBriefing) -> bool:
    if briefing.phase == "pre_regatta":
        return False
    tb = briefing.tidal_current_briefing
    if not tb:
        return False
    return bool(
        tb.tide_events
        or tb.modeled_currents is not None
        or any(cs.max_slack_events or cs.hourly_race_window for cs in tb.current_stations)
    )


def render_tides_currents_html(
    briefing: RegattaBriefing,
    *,
    default_back_href: str = "index.html",
    course_page_href: str | None = None,
    forecast_timeline_page_href: str | None = None,
    quick_tune_page_href: str | None = None,
    tuning_patterns_page_href: str | None = None,
    race_plan_page_href: str | None = None,
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
    boat_subpath_prefix: str = "",
) -> str:
    """Render standalone HTML page containing tabular NOAA tide and current predictions."""
    env = _jinja_env()
    template = env.get_template("tides_currents.html.j2")
    regatta_asset_prefix = "../../" if boat_subpath_prefix else "../"
    return template.render(
        briefing=briefing,
        tb=briefing.tidal_current_briefing,
        default_back_href=default_back_href,
        course_page_href=course_page_href,
        forecast_timeline_page_href=forecast_timeline_page_href,
        quick_tune_page_href=quick_tune_page_href,
        tuning_patterns_page_href=tuning_patterns_page_href,
        race_plan_page_href=race_plan_page_href,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
        boat_subpath_prefix=boat_subpath_prefix,
        regatta_asset_prefix=regatta_asset_prefix,
    )


def write_tides_currents_page(
    briefing: RegattaBriefing,
    briefings_dir: Path,
    *,
    stem: str,
    course_page_href: str | None = None,
    forecast_timeline_page_href: str | None = None,
    quick_tune_page_href: str | None = None,
    tuning_patterns_page_href: str | None = None,
    race_plan_page_href: str | None = None,
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
    boat_subpath_prefix: str = "",
) -> Path | None:
    """Write the per-briefing Tides & Currents tabular detail HTML page."""
    if not _has_tides_currents_tables(briefing):
        return None
    briefings_dir.mkdir(parents=True, exist_ok=True)
    tc_path = briefings_dir / tides_currents_filename(stem)
    html = render_tides_currents_html(
        briefing,
        default_back_href=f"{stem}.html",
        course_page_href=course_page_href,
        forecast_timeline_page_href=forecast_timeline_page_href,
        quick_tune_page_href=quick_tune_page_href,
        tuning_patterns_page_href=tuning_patterns_page_href,
        race_plan_page_href=race_plan_page_href,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
        boat_subpath_prefix=boat_subpath_prefix,
    )
    tc_path.write_text(html, encoding="utf-8")
    return tc_path


def tuning_patterns_filename(stem: str) -> str:
    """Return the per-briefing filename for Matched Tuning Guide Pattern Adjustments."""
    return f"{stem}_tuning_patterns.html"


def _has_tuning_patterns_content(briefing: RegattaBriefing) -> bool:
    bs = briefing.boat_setup_briefing
    return bool(bs and bs.matched_patterns)


def render_tuning_patterns_html(
    briefing: RegattaBriefing,
    *,
    default_back_href: str = "index.html",
    course_page_href: str | None = None,
    forecast_timeline_page_href: str | None = None,
    tides_currents_page_href: str | None = None,
    quick_tune_page_href: str | None = None,
    race_plan_page_href: str | None = None,
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
    boat_subpath_prefix: str = "",
) -> str:
    """Render standalone HTML page containing Matched Tuning Guide Pattern Adjustments."""
    env = _jinja_env()
    template = env.get_template("tuning_patterns.html.j2")
    return template.render(
        briefing=briefing,
        bs=briefing.boat_setup_briefing,
        default_back_href=default_back_href,
        course_page_href=course_page_href,
        forecast_timeline_page_href=forecast_timeline_page_href,
        tides_currents_page_href=tides_currents_page_href,
        quick_tune_page_href=quick_tune_page_href,
        race_plan_page_href=race_plan_page_href,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
        boat_subpath_prefix=boat_subpath_prefix,
    )


def write_tuning_patterns_page(
    briefing: RegattaBriefing,
    briefings_dir: Path,
    *,
    stem: str,
    course_page_href: str | None = None,
    forecast_timeline_page_href: str | None = None,
    tides_currents_page_href: str | None = None,
    quick_tune_page_href: str | None = None,
    race_plan_page_href: str | None = None,
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
    boat_subpath_prefix: str = "",
) -> Path | None:
    """Write the per-briefing Matched Tuning Guide Pattern Adjustments HTML page."""
    if not _has_tuning_patterns_content(briefing):
        return None
    briefings_dir.mkdir(parents=True, exist_ok=True)
    tp_path = briefings_dir / tuning_patterns_filename(stem)
    html = render_tuning_patterns_html(
        briefing,
        default_back_href=f"{stem}.html",
        course_page_href=course_page_href,
        forecast_timeline_page_href=forecast_timeline_page_href,
        tides_currents_page_href=tides_currents_page_href,
        quick_tune_page_href=quick_tune_page_href,
        race_plan_page_href=race_plan_page_href,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
        boat_subpath_prefix=boat_subpath_prefix,
    )
    tp_path.write_text(html, encoding="utf-8")
    return tp_path


def race_plan_filename(stem: str) -> str:
    """Return the per-briefing filename for the standalone Written Race Plan page."""
    return f"{stem}_race_plan.html"


def telemetry_filename(stem: str) -> str:
    """Return the per-briefing filename for the standalone Race Telemetry & Track Analysis page."""
    return f"{stem}_telemetry.html"


def build_race_telemetry_chart_data(race: object) -> dict | None:
    """Build synchronized SVG chart geometry and JSON hover data for one TelemetryRaceSummary."""
    pts = list(getattr(race, "chart_points", None) or [])
    if len(pts) < 2:
        return None

    width = 960.0
    pad_l = 52.0
    pad_r = 18.0
    pad_t = 16.0
    pad_b = 26.0
    plot_w = width - pad_l - pad_r
    plot_r = width - pad_r

    sog_h = 185.0
    heel_h = 165.0
    drift_h = 165.0
    sog_plot_h = sog_h - pad_t - pad_b
    heel_plot_h = heel_h - pad_t - 12.0
    drift_plot_h = drift_h - pad_t - pad_b
    sog_plot_b = pad_t + sog_plot_h
    heel_plot_b = pad_t + heel_plot_h
    drift_plot_b = pad_t + drift_plot_h

    max_el = max(1.0, float(pts[-1].elapsed_sec))
    min_el = float(pts[0].elapsed_sec)
    span_el = max(1.0, max_el - min_el)

    def _x_for_el(el: float) -> float:
        return round(pad_l + ((el - min_el) / span_el) * plot_w, 1)

    # SOG scale (0 .. ceil(max_sog + 0.5))
    sog_vals = [float(p.sog_kts) for p in pts]
    sog_max = max(6.0, math.ceil(max(sog_vals) + 0.5))
    target_spd = getattr(race, "target_speed_kts", None)
    if target_spd is not None:
        sog_max = max(sog_max, math.ceil(float(target_spd) + 1.0))

    def _y_sog(v: float) -> float:
        frac = max(0.0, min(1.0, v / sog_max))
        return round(sog_plot_b - frac * sog_plot_h, 1)

    sog_step = 2.0 if sog_max <= 10.0 else 3.0
    sog_y_ticks = []
    v = 0.0
    while v <= sog_max + 0.01:
        sog_y_ticks.append({"y": _y_sog(v), "label": f"{v:.0f}"})
        v += sog_step

    # Heel & Trim symmetric scale
    heel_vals = [float(p.heel) for p in pts]
    trim_vals = [float(p.trim) for p in pts]
    heel_lim = max(10.0, math.ceil(max(max(abs(x) for x in heel_vals), max(abs(x) for x in trim_vals), 5.0) / 5.0) * 5.0)

    def _y_heel(v: float) -> float:
        clamped = max(-heel_lim, min(heel_lim, v))
        frac = (clamped + heel_lim) / (2.0 * heel_lim)
        return round(heel_plot_b - frac * heel_plot_h, 1)

    heel_y_ticks = [
        {"y": _y_heel(val), "label": f"{val:+.0f}°" if val != 0 else "0°", "is_zero": val == 0}
        for val in (-heel_lim, -heel_lim / 2.0, 0.0, heel_lim / 2.0, heel_lim)
    ]

    # Drift scale (COG - HDG)
    drift_vals = [float(p.drift_deg) for p in pts if p.drift_deg is not None]
    drift_lim = max(15.0, min(60.0, math.ceil((max((abs(x) for x in drift_vals), default=15.0) + 2.0) / 5.0) * 5.0))

    def _y_drift(v: float) -> float:
        clamped = max(-drift_lim, min(drift_lim, v))
        frac = (clamped + drift_lim) / (2.0 * drift_lim)
        return round(drift_plot_b - frac * drift_plot_h, 1)

    drift_y_ticks = [
        {"y": _y_drift(val), "label": f"{val:+.0f}°" if val != 0 else "0°", "is_zero": val == 0}
        for val in (-drift_lim, -drift_lim / 2.0, 0.0, drift_lim / 2.0, drift_lim)
    ]

    sog_coords: list[str] = []
    heel_coords: list[str] = []
    trim_coords: list[str] = []
    drift_coords: list[str] = []
    hover_points: list[dict] = []

    for p in pts:
        x = _x_for_el(float(p.elapsed_sec))
        ys = _y_sog(float(p.sog_kts))
        yh = _y_heel(float(p.heel))
        yt = _y_heel(float(p.trim))
        yd = _y_drift(float(p.drift_deg)) if p.drift_deg is not None else None

        sog_coords.append(f"{x},{ys}")
        heel_coords.append(f"{x},{yh}")
        trim_coords.append(f"{x},{yt}")
        if yd is not None:
            drift_coords.append(f"{x},{yd}")

        hover_points.append(
            {
                "x": x,
                "y_sog": ys,
                "y_heel": yh,
                "y_trim": yt,
                "y_drift": yd,
                "t": p.local_time_label,
                "leg": p.leg_label,
                "sog": round(float(p.sog_kts), 2),
                "hdg": round(float(p.hdg_true), 1),
                "cog": round(float(p.cog), 1),
                "drift": round(float(p.drift_deg), 1) if p.drift_deg is not None else None,
                "heel": round(float(p.heel), 1),
                "trim": round(float(p.trim), 2),
            }
        )

    first_x = _x_for_el(float(pts[0].elapsed_sec))
    last_x = _x_for_el(float(pts[-1].elapsed_sec))
    sog_area_points = f"{first_x},{sog_plot_b} " + " ".join(sog_coords) + f" {last_x},{sog_plot_b}"

    # X-axis time ticks (~6 evenly spaced labels)
    tick_count = min(7, len(pts))
    x_ticks = []
    for k in range(tick_count):
        idx = int(round(k * (len(pts) - 1) / max(1, tick_count - 1)))
        p = pts[idx]
        x_ticks.append({"x": _x_for_el(float(p.elapsed_sec)), "label": p.local_time_label[:5]})

    # Mark rounding vertical guide lines
    mark_lines = []
    for rnd in (getattr(race, "mark_roundings", None) or []):
        el = float(rnd.elapsed_sec)
        if min_el <= el <= max_el:
            mark_lines.append({"x": _x_for_el(el), "label": f"M{rnd.mark_id}" if rnd.mark_id.isdigit() else rnd.mark_id})

    points_json = json.dumps(hover_points, separators=(",", ":")).replace("</", "<\\/")

    return {
        "width": int(width),
        "pad_l": pad_l,
        "pad_t": pad_t,
        "plot_w": plot_w,
        "plot_r": plot_r,
        "sog_height": int(sog_h),
        "sog_plot_h": sog_plot_h,
        "sog_plot_b": sog_plot_b,
        "heel_height": int(heel_h),
        "heel_plot_h": heel_plot_h,
        "heel_plot_b": heel_plot_b,
        "drift_height": int(drift_h),
        "drift_plot_h": drift_plot_h,
        "drift_plot_b": drift_plot_b,
        "sog_y_ticks": sog_y_ticks,
        "heel_y_ticks": heel_y_ticks,
        "drift_y_ticks": drift_y_ticks,
        "x_ticks": x_ticks,
        "mark_lines": mark_lines,
        "target_speed_y": _y_sog(float(target_spd)) if target_spd is not None else None,
        "sog_line_points": " ".join(sog_coords),
        "sog_area_points": sog_area_points,
        "heel_line_points": " ".join(heel_coords),
        "trim_line_points": " ".join(trim_coords),
        "drift_line_points": " ".join(drift_coords),
        "points_json": points_json,
    }


def render_telemetry_html(
    briefing: RegattaBriefing,
    *,
    default_back_href: str = "index.html",
    tides_currents_page_href: str | None = None,
    pre_day_plan_href: str | None = None,
    regatta_asset_prefix: str = "../",
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
) -> str:
    """Render standalone interactive HTML page with GPS track maps, SVG charts, and leg/maneuver tables."""
    env = _jinja_env()
    template = env.get_template("telemetry.html.j2")
    rt = briefing.race_telemetry
    race_charts = [build_race_telemetry_chart_data(r) for r in (rt.races if rt else [])]
    return template.render(
        briefing=briefing,
        rt=rt,
        race_charts=race_charts,
        default_back_href=default_back_href,
        tides_currents_page_href=tides_currents_page_href,
        pre_day_plan_href=pre_day_plan_href or None,
        regatta_asset_prefix=regatta_asset_prefix,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
    )


def write_telemetry_page(
    briefing: RegattaBriefing,
    briefings_dir: Path,
    *,
    stem: str,
    tides_currents_page_href: str | None = None,
    pre_day_plan_href: str | None = None,
    regatta_asset_prefix: str = "../",
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
) -> Path | None:
    """Write the per-briefing Race Telemetry & Track Analysis standalone HTML page."""
    if not _has_race_telemetry_content(briefing):
        return None
    briefings_dir.mkdir(parents=True, exist_ok=True)
    tel_path = briefings_dir / telemetry_filename(stem)
    html = render_telemetry_html(
        briefing,
        default_back_href=f"{stem}.html",
        tides_currents_page_href=tides_currents_page_href,
        pre_day_plan_href=pre_day_plan_href,
        regatta_asset_prefix=regatta_asset_prefix,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
    )
    tel_path.write_text(html, encoding="utf-8")
    return tel_path


def render_race_plan_html(
    briefing: RegattaBriefing,
    *,
    default_back_href: str = "index.html",
    course_page_href: str | None = None,
    forecast_timeline_page_href: str | None = None,
    tides_currents_page_href: str | None = None,
    quick_tune_page_href: str | None = None,
    tuning_patterns_page_href: str | None = None,
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
    boat_subpath_prefix: str = "",
) -> str:
    """Render standalone print-friendly HTML page containing the Coach's Written Race Plan."""
    env = _jinja_env()
    template = env.get_template("race_plan.html.j2")
    return template.render(
        briefing=briefing,
        sc=briefing.strategic_considerations,
        default_back_href=default_back_href,
        course_page_href=course_page_href,
        forecast_timeline_page_href=forecast_timeline_page_href,
        tides_currents_page_href=tides_currents_page_href,
        quick_tune_page_href=quick_tune_page_href,
        tuning_patterns_page_href=tuning_patterns_page_href,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
        boat_subpath_prefix=boat_subpath_prefix,
    )


def write_race_plan_page(
    briefing: RegattaBriefing,
    briefings_dir: Path,
    *,
    stem: str,
    course_page_href: str | None = None,
    forecast_timeline_page_href: str | None = None,
    tides_currents_page_href: str | None = None,
    quick_tune_page_href: str | None = None,
    tuning_patterns_page_href: str | None = None,
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
    boat_subpath_prefix: str = "",
) -> Path | None:
    """Write the per-briefing Coach's Written Race Plan standalone HTML page."""
    if not _has_written_race_plan_content(briefing):
        return None
    briefings_dir.mkdir(parents=True, exist_ok=True)
    rp_path = briefings_dir / race_plan_filename(stem)
    html = render_race_plan_html(
        briefing,
        default_back_href=f"{stem}.html",
        course_page_href=course_page_href,
        forecast_timeline_page_href=forecast_timeline_page_href,
        tides_currents_page_href=tides_currents_page_href,
        quick_tune_page_href=quick_tune_page_href,
        tuning_patterns_page_href=tuning_patterns_page_href,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
        boat_subpath_prefix=boat_subpath_prefix,
    )
    rp_path.write_text(html, encoding="utf-8")
    return rp_path


def _resolve_pre_day_plan_href(
    source_pre_day_file: str,
    *,
    target_dir: Path,
    briefings_dir: Path,
    clean_slug: str,
    stem: str,
) -> str:
    """Resolve a verified relative href from an end_of_day page to Day N's morning race plan.

    Prefers the dedicated `<pre_stem>_race_plan.html` page (with `?from=` back-link), falls back
    to `<pre_stem>.html#strategic-considerations` for legacy pre-day pages, and returns `""` when
    no target file exists on disk (preventing broken links in isolated per-boat exports).
    """
    raw = (source_pre_day_file or "").strip()
    if not raw:
        return ""
    pre_stem = Path(raw).stem
    rp_name = race_plan_filename(pre_stem)
    pre_html_name = f"{pre_stem}.html"

    # 1. Same directory (canonical per-boat folder, shared root, or flattened export bundle)
    if (target_dir / rp_name).is_file():
        return f"{rp_name}?from={stem}.html"
    if (target_dir / pre_html_name).is_file():
        return f"{pre_html_name}#strategic-considerations"

    # 2. Root fallback when rendering inside a non-flattened per-boat subfolder
    if clean_slug and briefings_dir.resolve() != target_dir.resolve():
        if (briefings_dir / rp_name).is_file():
            return f"../{rp_name}?from={clean_slug}/{stem}.html"
        if (briefings_dir / pre_html_name).is_file():
            return f"../{pre_html_name}#strategic-considerations"

    return ""


def render_briefing_html(
    briefing: RegattaBriefing,
    stem: str,
    *,
    course_page_href: str | None = None,
    forecast_timeline_page_href: str | None = None,
    tides_currents_page_href: str | None = None,
    quick_tune_page_href: str | None = None,
    tuning_patterns_page_href: str | None = None,
    race_plan_page_href: str | None = None,
    pre_day_plan_href: str | None = None,
    telemetry_page_href: str | None = None,
    regatta_asset_prefix: str = "../",
    regatta_hub_href: str = "index.html",
    master_hub_href: str = "../../index.html",
    boat_subpath_prefix: str = "",
) -> str:
    """Render a standalone, offline-friendly HTML briefing page."""
    env = _jinja_env()
    template = env.get_template("briefing.html.j2")
    eff_course_href = course_page_href
    if eff_course_href is None and briefing.phase == "pre_day" and _has_course_content(briefing):
        eff_course_href = (
            f"../{COURSE_PAGE_FILENAME}" if boat_subpath_prefix else COURSE_PAGE_FILENAME
        )
    eff_ft_href = forecast_timeline_page_href
    if eff_ft_href is None and _has_forecast_timeline_content(briefing):
        eff_ft_href = forecast_timeline_filename(stem)
    eff_tc_href = tides_currents_page_href
    if eff_tc_href is None and _has_tides_currents_tables(briefing):
        eff_tc_href = tides_currents_filename(stem)
    eff_qt_href = quick_tune_page_href
    if (
        eff_qt_href is None
        and briefing.phase in ("pre_day", "pre_regatta")
        and _has_quick_tune_content(briefing)
    ):
        eff_qt_href = QUICK_TUNE_PAGE_FILENAME
    eff_tp_href = tuning_patterns_page_href
    if (
        eff_tp_href is None
        and briefing.phase in ("pre_day", "pre_regatta")
        and _has_tuning_patterns_content(briefing)
    ):
        eff_tp_href = tuning_patterns_filename(stem)
    eff_rp_href = race_plan_page_href
    if eff_rp_href is None and _has_written_race_plan_content(briefing):
        eff_rp_href = race_plan_filename(stem)
    eff_tel_href = telemetry_page_href
    if eff_tel_href is None and _has_race_telemetry_content(briefing):
        eff_tel_href = telemetry_filename(stem)
    eff_pre_day_href = pre_day_plan_href
    if (
        eff_pre_day_href is None
        and briefing.phase == "end_of_day"
        and (briefing.boat_name_focus or "").strip()
        and briefing.plan_execution_review
        and briefing.plan_execution_review.source_pre_day_file
    ):
        pre_stem = Path(briefing.plan_execution_review.source_pre_day_file).stem
        eff_pre_day_href = f"{race_plan_filename(pre_stem)}?from={stem}.html"
    matched_band_summaries = summarize_matched_wind_bands(
        briefing,
        quick_tune_page_href=eff_qt_href,
        stem=stem,
    )
    return template.render(
        briefing=briefing,
        stem=stem,
        course_page_href=eff_course_href,
        forecast_timeline_page_href=eff_ft_href,
        tides_currents_page_href=eff_tc_href,
        quick_tune_page_href=eff_qt_href,
        tuning_patterns_page_href=eff_tp_href,
        race_plan_page_href=eff_rp_href,
        pre_day_plan_href=eff_pre_day_href or None,
        telemetry_page_href=eff_tel_href,
        regatta_asset_prefix=regatta_asset_prefix,
        regatta_hub_href=regatta_hub_href,
        master_hub_href=master_hub_href,
        boat_subpath_prefix=boat_subpath_prefix,
        matched_band_summaries=matched_band_summaries,
    )


def write_briefing_outputs(
    briefing: RegattaBriefing,
    briefings_dir: Path,
    stem: str,
    *,
    boat_slug: str | None = None,
) -> dict[str, Path]:
    """Write .json, .md, and standalone .html files (plus shared & per-boat reference pages) and update hubs.

    When `boat_slug` is provided (e.g., `'velvet_hammer'`, `'dragonfly'`), outputs are written
    into `briefings_dir / boat_slug/` so multiple boats competing in the same regatta keep
    isolated briefings, Quick-Tune pages, Pattern Adjustments, Forecast Timelines, and Tides &
    Currents detail pages while sharing the regatta's `courses_marks_diagrams.html`, `images/`,
    `feedback/`, and `briefings/index.html` hub.
    """
    clean_slug = (boat_slug or "").strip().strip("/\\")
    target_dir = (briefings_dir / clean_slug) if clean_slug else briefings_dir
    briefings_dir.mkdir(parents=True, exist_ok=True)
    target_dir.mkdir(parents=True, exist_ok=True)

    regatta_asset_prefix = "../../" if clean_slug else "../"
    regatta_hub_href = "../index.html" if clean_slug else "index.html"
    master_hub_href = "../../../index.html" if clean_slug else "../../index.html"
    boat_subpath_prefix = f"{clean_slug}/" if clean_slug else ""

    json_path = target_dir / f"{stem}.json"
    md_path = target_dir / f"{stem}.md"
    html_path = target_dir / f"{stem}.html"

    # Course, Marks & Diagrams (Page 2) is shared across all boats at regatta briefings_dir
    course_page_path: Path | None = None
    course_page_href: str | None = None
    if briefing.phase == "pre_day":
        course_page_path, _ = write_course_diagrams_page(
            briefing,
            briefings_dir,
            default_back_href=f"{boat_subpath_prefix}{stem}.html",
        )
        if course_page_path is not None:
            course_page_href = (
                f"../{course_page_path.name}" if clean_slug else course_page_path.name
            )

    # Quick-Tune Reference lives per-boat inside target_dir
    quick_tune_path: Path | None = None
    quick_tune_href: str | None = None
    if briefing.phase in ("pre_day", "pre_regatta") and _has_quick_tune_content(briefing):
        quick_tune_path, _ = write_quick_tune_reference_page(
            briefing,
            target_dir,
            default_back_href=f"{stem}.html",
            course_page_href=course_page_href,
            regatta_hub_href=regatta_hub_href,
            master_hub_href=master_hub_href,
            boat_subpath_prefix=boat_subpath_prefix,
        )
        if quick_tune_path is not None:
            quick_tune_href = quick_tune_path.name

    # Pre-compute per-briefing detail page hrefs so detail pages can cross-link cleanly
    has_ft = _has_forecast_timeline_content(briefing)
    has_tc = _has_tides_currents_tables(briefing)
    has_tp = briefing.phase in ("pre_day", "pre_regatta") and _has_tuning_patterns_content(briefing)
    has_rp = _has_written_race_plan_content(briefing)
    has_tel = _has_race_telemetry_content(briefing)

    forecast_timeline_href: str | None = forecast_timeline_filename(stem) if has_ft else None
    tides_currents_href: str | None = tides_currents_filename(stem) if has_tc else None
    tuning_patterns_href: str | None = tuning_patterns_filename(stem) if has_tp else None
    race_plan_href: str | None = race_plan_filename(stem) if has_rp else None
    telemetry_href: str | None = telemetry_filename(stem) if has_tel else None

    forecast_timeline_path: Path | None = None
    if has_ft:
        forecast_timeline_path = write_forecast_timeline_page(
            briefing,
            target_dir,
            stem=stem,
            course_page_href=course_page_href,
            tides_currents_page_href=tides_currents_href,
            quick_tune_page_href=quick_tune_href,
            tuning_patterns_page_href=tuning_patterns_href,
            race_plan_page_href=race_plan_href,
            regatta_hub_href=regatta_hub_href,
            master_hub_href=master_hub_href,
            boat_subpath_prefix=boat_subpath_prefix,
        )

    tides_currents_path: Path | None = None
    if has_tc:
        tides_currents_path = write_tides_currents_page(
            briefing,
            target_dir,
            stem=stem,
            course_page_href=course_page_href,
            forecast_timeline_page_href=forecast_timeline_href,
            quick_tune_page_href=quick_tune_href,
            tuning_patterns_page_href=tuning_patterns_href,
            race_plan_page_href=race_plan_href,
            regatta_hub_href=regatta_hub_href,
            master_hub_href=master_hub_href,
            boat_subpath_prefix=boat_subpath_prefix,
        )

    tuning_patterns_path: Path | None = None
    if has_tp:
        tuning_patterns_path = write_tuning_patterns_page(
            briefing,
            target_dir,
            stem=stem,
            course_page_href=course_page_href,
            forecast_timeline_page_href=forecast_timeline_href,
            tides_currents_page_href=tides_currents_href,
            quick_tune_page_href=quick_tune_href,
            race_plan_page_href=race_plan_href,
            regatta_hub_href=regatta_hub_href,
            master_hub_href=master_hub_href,
            boat_subpath_prefix=boat_subpath_prefix,
        )

    race_plan_path: Path | None = None
    if has_rp:
        race_plan_path = write_race_plan_page(
            briefing,
            target_dir,
            stem=stem,
            course_page_href=course_page_href,
            forecast_timeline_page_href=forecast_timeline_href,
            tides_currents_page_href=tides_currents_href,
            quick_tune_page_href=quick_tune_href,
            tuning_patterns_page_href=tuning_patterns_href,
            regatta_hub_href=regatta_hub_href,
            master_hub_href=master_hub_href,
            boat_subpath_prefix=boat_subpath_prefix,
        )

    pre_day_plan_href = ""
    if (
        briefing.phase == "end_of_day"
        and (briefing.boat_name_focus or "").strip()
        and briefing.plan_execution_review
        and briefing.plan_execution_review.source_pre_day_file
    ):
        pre_day_plan_href = _resolve_pre_day_plan_href(
            briefing.plan_execution_review.source_pre_day_file,
            target_dir=target_dir,
            briefings_dir=briefings_dir,
            clean_slug=clean_slug,
            stem=stem,
        )

    telemetry_path: Path | None = None
    if has_tel:
        telemetry_path = write_telemetry_page(
            briefing,
            target_dir,
            stem=stem,
            tides_currents_page_href=tides_currents_href,
            pre_day_plan_href=pre_day_plan_href,
            regatta_asset_prefix=regatta_asset_prefix,
            regatta_hub_href=regatta_hub_href,
            master_hub_href=master_hub_href,
        )

    json_path.write_text(briefing.model_dump_json(indent=2), encoding="utf-8")
    md_path.write_text(
        render_briefing_markdown(briefing, regatta_asset_prefix=regatta_asset_prefix),
        encoding="utf-8",
    )
    html_path.write_text(
        render_briefing_html(
            briefing,
            stem=stem,
            course_page_href=course_page_href,
            forecast_timeline_page_href=forecast_timeline_href,
            tides_currents_page_href=tides_currents_href,
            quick_tune_page_href=quick_tune_href,
            tuning_patterns_page_href=tuning_patterns_href,
            race_plan_page_href=race_plan_href,
            pre_day_plan_href=pre_day_plan_href,
            telemetry_page_href=telemetry_href,
            regatta_asset_prefix=regatta_asset_prefix,
            regatta_hub_href=regatta_hub_href,
            master_hub_href=master_hub_href,
            boat_subpath_prefix=boat_subpath_prefix,
        ),
        encoding="utf-8",
    )

    boat_hub_path: Path | None = None
    if clean_slug:
        boat_hub_path = write_boat_briefings_hub(
            target_dir,
            regatta_briefings_dir=briefings_dir,
            regatta_name=briefing.regatta_name,
            regatta_id=briefing.regatta_id,
            boat_name=briefing.boat_name_focus or clean_slug,
            boat_slug=clean_slug,
        )

    hub_path = write_regatta_briefings_hub(briefings_dir, briefing.regatta_name, briefing.regatta_id)
    outputs: dict[str, Path] = {
        "json": json_path,
        "md": md_path,
        "html": html_path,
        "hub": hub_path,
    }
    if boat_hub_path is not None:
        outputs["boat_hub"] = boat_hub_path
    if course_page_path is not None:
        outputs["courses_html"] = course_page_path
    if forecast_timeline_path is not None:
        outputs["forecast_timeline_html"] = forecast_timeline_path
    if tides_currents_path is not None:
        outputs["tides_currents_html"] = tides_currents_path
    if quick_tune_path is not None:
        outputs["quick_tune_html"] = quick_tune_path
    if tuning_patterns_path is not None:
        outputs["tuning_patterns_html"] = tuning_patterns_path
    if race_plan_path is not None:
        outputs["race_plan_html"] = race_plan_path
    if telemetry_path is not None:
        outputs["telemetry_html"] = telemetry_path
    return outputs


def _build_hub_item(
    json_file: Path,
    *,
    regatta_briefings_dir: Path,
    href_prefix: str = "",
    course_page_href_base: str = COURSE_PAGE_FILENAME,
    boat_subpath_for_course_from: str = "",
    include_boat_label: bool = False,
) -> dict | None:
    stem = json_file.stem
    try:
        data = json.loads(json_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    phase = data.get("phase", "")
    day_num = data.get("day_number")
    target_date = data.get("target_date") or ""
    boat_name = data.get("boat_name_focus") or ""
    phase_label = _PHASE_LABELS.get(phase, phase)
    if day_num:
        phase_label = f"{phase_label} · Day {day_num}"

    meta_parts = []
    if boat_name and not include_boat_label:
        meta_parts.append(f"Boat: {boat_name}")
    if target_date:
        meta_parts.append(f"Race Date: {target_date}")
    if data.get("generated_at"):
        meta_parts.append(f"Generated: {data['generated_at']}")

    parent_dir = json_file.parent
    extra_links = [
        ("HTML", f"{href_prefix}{stem}.html"),
        ("Markdown", f"{href_prefix}{stem}.md"),
        ("JSON", f"{href_prefix}{stem}.json"),
    ]
    if phase == "pre_day" and (regatta_briefings_dir / COURSE_PAGE_FILENAME).exists():
        extra_links.insert(
            1,
            (
                "Courses & Marks (P2)",
                f"{course_page_href_base}?from={boat_subpath_for_course_from}{stem}.html",
            ),
        )
    if phase in ("pre_day", "pre_regatta") and (parent_dir / QUICK_TUNE_PAGE_FILENAME).exists():
        extra_links.insert(
            2 if len(extra_links) >= 2 and "Courses" in extra_links[1][0] else 1,
            ("Quick-Tune Ref", f"{href_prefix}{QUICK_TUNE_PAGE_FILENAME}?from={stem}.html"),
        )
    ft_file = forecast_timeline_filename(stem)
    if (parent_dir / ft_file).exists():
        extra_links.append(("Forecast Timeline", f"{href_prefix}{ft_file}?from={stem}.html"))
    tc_file = tides_currents_filename(stem)
    if phase != "pre_regatta" and (parent_dir / tc_file).exists():
        extra_links.append(("Tides & Currents", f"{href_prefix}{tc_file}?from={stem}.html"))
    tp_file = tuning_patterns_filename(stem)
    if phase in ("pre_day", "pre_regatta") and (parent_dir / tp_file).exists():
        extra_links.append(("Pattern Adjustments", f"{href_prefix}{tp_file}?from={stem}.html"))
    rp_file = race_plan_filename(stem)
    if phase == "pre_day" and (parent_dir / rp_file).exists():
        extra_links.insert(1, ("Written Race Plan", f"{href_prefix}{rp_file}?from={stem}.html"))
    tel_file = telemetry_filename(stem)
    if phase == "end_of_day" and (parent_dir / tel_file).exists():
        extra_links.insert(1, ("Telemetry & Tracks", f"{href_prefix}{tel_file}?from={stem}.html"))

    # Compute deterministic descending sort metadata:
    # - Most recent race day / date first (Day 2 above Day 1)
    # - Within the same day, post-race (end_of_day) ALWAYS above pre-race (pre_day)
    # - Pre-regatta (pre_regatta) ALWAYS at the bottom
    eff_day = -1
    if isinstance(day_num, int):
        eff_day = day_num
    else:
        m_day = re.search(r"day_(\d+)", stem, re.IGNORECASE)
        if m_day:
            eff_day = int(m_day.group(1))

    date_ord = 0
    if isinstance(target_date, str) and target_date.strip():
        try:
            date_ord = date.fromisoformat(target_date.strip()[:10]).toordinal()
        except ValueError:
            date_ord = 0

    is_pre_regatta = 1 if phase == "pre_regatta" else 0
    phase_rank = {"end_of_day": 0, "pre_day": 1, "pre_regatta": 3}.get(phase, 2)
    boat_label = (boat_name or parent_dir.name) if include_boat_label and href_prefix else ""

    return {
        "boat_label": boat_label,
        "phase": phase,
        "phase_label": phase_label,
        "title": data.get("headline") or stem,
        "href": f"{href_prefix}{stem}.html",
        "meta": " · ".join(meta_parts),
        "extra_links": extra_links,
        "_sort_key": (
            is_pre_regatta,
            -eff_day if not is_pre_regatta else 0,
            -date_ord if not is_pre_regatta else 0,
            phase_rank,
            boat_label.lower(),
            stem.lower(),
        ),
    }


def _sort_hub_items(items: list[dict]) -> list[dict]:
    """Order hub items newest-first (Day N > Day N-1, end_of_day > pre_day, pre_regatta always last)."""
    return sorted(items, key=lambda it: it.get("_sort_key", (2, 0, 0, 9, "", "")))


def write_boat_briefings_hub(
    boat_briefings_dir: Path,
    *,
    regatta_briefings_dir: Path,
    regatta_name: str,
    regatta_id: str,
    boat_name: str,
    boat_slug: str,
) -> Path:
    """Build regattas/<slug>/briefings/<boat_slug>/index.html linking all briefings for one boat."""
    boat_briefings_dir.mkdir(parents=True, exist_ok=True)
    items: list[dict] = []
    for json_file in sorted(boat_briefings_dir.glob("*.json")):
        item = _build_hub_item(
            json_file,
            regatta_briefings_dir=regatta_briefings_dir,
            href_prefix="",
            course_page_href_base=f"../{COURSE_PAGE_FILENAME}",
            boat_subpath_for_course_from=f"{boat_slug}/",
            include_boat_label=False,
        )
        if item is not None:
            items.append(item)

    items = _sort_hub_items(items)
    env = _jinja_env()
    html = env.get_template("hub.html.j2").render(
        title=f"{boat_name} — {regatta_name} Briefings",
        subtitle=f"Regatta ID: {regatta_id} · Boat: {boat_name} · All Pre-Regatta, Morning, and End-of-Day Briefings",
        back_href="../index.html",
        back_label=f"All Regatta Briefings ({regatta_name})",
        items=items,
        updated_at=datetime.now().astimezone().isoformat(),
    )
    hub_path = boat_briefings_dir / "index.html"
    hub_path.write_text(html, encoding="utf-8")
    return hub_path


def write_regatta_briefings_hub(
    briefings_dir: Path,
    regatta_name: str,
    regatta_id: str,
) -> Path:
    """Build regattas/<slug>/briefings/index.html linking root and per-boat subfolder briefings."""
    briefings_dir.mkdir(parents=True, exist_ok=True)
    items: list[dict] = []

    # 1. Per-boat subfolders (e.g. briefings/velvet_hammer/*.json, briefings/dragonfly/*.json)
    for subdir in sorted(briefings_dir.iterdir()):
        if not subdir.is_dir() or subdir.name.startswith(".") or subdir.name.startswith("_"):
            continue
        sub_slug = subdir.name
        for json_file in sorted(subdir.glob("*.json")):
            item = _build_hub_item(
                json_file,
                regatta_briefings_dir=briefings_dir,
                href_prefix=f"{sub_slug}/",
                course_page_href_base=COURSE_PAGE_FILENAME,
                boat_subpath_for_course_from=f"{sub_slug}/",
                include_boat_label=True,
            )
            if item is not None:
                items.append(item)

    # 2. Direct root-level briefings (no boat folder / legacy briefings)
    for json_file in sorted(briefings_dir.glob("*.json")):
        item = _build_hub_item(
            json_file,
            regatta_briefings_dir=briefings_dir,
            href_prefix="",
            course_page_href_base=COURSE_PAGE_FILENAME,
            boat_subpath_for_course_from="",
            include_boat_label=False,
        )
        if item is not None:
            items.append(item)

    items = _sort_hub_items(items)
    env = _jinja_env()
    html = env.get_template("hub.html.j2").render(
        title=f"{regatta_name} — Briefings",
        subtitle=f"Regatta ID: {regatta_id} · All Pre-Regatta, Morning, and End-of-Day Briefings",
        back_href="../../index.html",
        back_label="Master Regatta Hub",
        items=items,
        updated_at=datetime.now().astimezone().isoformat(),
    )
    hub_path = briefings_dir / "index.html"
    hub_path.write_text(html, encoding="utf-8")
    return hub_path


def write_master_hub(
    output_root: Path,
    *,
    title: str = "Sailing Coach — Regatta Briefings Hub",
    subtitle: str = "Pre-Regatta, Morning Pre-Day, and End-of-Day Briefings",
) -> Path:
    """Build <output_root>/index.html linking every regatta folder that has generated briefings."""
    output_root.mkdir(parents=True, exist_ok=True)
    items: list[dict] = []

    for regatta_dir in sorted(output_root.iterdir()):
        if not regatta_dir.is_dir():
            continue
        briefings_dir = regatta_dir / "briefings"
        hub_file = briefings_dir / "index.html"
        if not hub_file.exists():
            continue

        json_files = sorted(briefings_dir.glob("*.json")) + sorted(briefings_dir.glob("*/*.json"))
        regatta_title = regatta_dir.name
        venue_meta = ""
        if json_files:
            try:
                sample = json.loads(json_files[-1].read_text(encoding="utf-8"))
                regatta_title = sample.get("regatta_name") or regatta_dir.name
                venue = sample.get("regatta_summary", {}).get("venue", {})
                lat, lon = venue.get("latitude"), venue.get("longitude")
                coord_txt = f" ({lat:.4f}, {lon:.4f})" if lat is not None and lon is not None else ""
                venue_meta = f"{venue.get('venue_name', '')}{coord_txt} · {len(json_files)} briefing(s)"
            except Exception:
                venue_meta = f"{len(json_files)} briefing(s)"

        items.append(
            {
                "phase": "",
                "phase_label": "",
                "title": regatta_title,
                "href": f"{regatta_dir.name}/briefings/index.html",
                "meta": venue_meta,
                "extra_links": [
                    ("Briefings Hub", f"{regatta_dir.name}/briefings/index.html"),
                ],
            }
        )

    env = _jinja_env()
    html = env.get_template("hub.html.j2").render(
        title=title,
        subtitle=subtitle,
        back_href="",
        back_label="",
        items=items,
        updated_at=datetime.now().astimezone().isoformat(),
    )
    master_path = output_root / "index.html"
    master_path.write_text(html, encoding="utf-8")
    return master_path
