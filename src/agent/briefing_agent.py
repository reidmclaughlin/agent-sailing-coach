import json
import os
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from google import genai
from google.genai import types

from src.agent.env import get_gemini_api_key
from src.agent.progress import ProgressReporter
from src.briefing.scheduler import (
    BriefingRequest,
    max_completed_races_through_day,
    results_cutoff_day,
)
from src.models.boat import BoatConfig
from src.models.briefing import (
    BoatSetupBriefing,
    BoatSetupCommentaryDraft,
    BriefingPhase,
    CompetitorFeedbackSection,
    CoordinateMatch,
    CourseDiagramRef,
    CourseInfo,
    DailyWeatherBriefing,
    LogisticsChecklist,
    PlanExecutionReview,
    ProcessGoalCheck,
    RaceDaySchedule,
    RaceImpactNote,
    RaceTelemetryBriefing,
    RaceTelemetryCommentaryDraft,
    RegattaBriefing,
    RegattaBriefingSynthesis,
    RegattaScheduleExtraction,
    TacticalTideCurrentAnalysis,
    TidalCurrentBriefing,
    WeatherBriefing,
)
from src.models.regatta import RegattaInput
from src.providers.base import RegattaProvider
from src.tools.boats import (
    DEFAULT_BOATS_DIR,
    boat_folder_slug,
    normalize_alnum,
    resolve_boat_config,
    resolve_tuning_guide_pdf_path,
)
from src.tools.coordinates import extract_coordinates_from_text, geocode_venue
from src.tools.course_area import resolve_course_area
from src.tools.documents import extract_course_diagram_images
from src.tools.feedback import load_feedback_for_briefing
from src.tools.fleet import filter_fleet_entries_for_briefing
from src.tools.noaa_tides import get_tidal_current_brief as fetch_noaa_tidal_current_brief
from src.tools.results import _normalize_class_key, filter_results_for_briefing
from src.tools.telemetry import build_llm_telemetry_payload, load_race_telemetry_for_briefing
from src.render.track_map_renderer import render_race_track_map
from src.tools.tuning import (
    extract_tuning_guide_profile,
    match_tuning_guide_to_forecast,
    tuning_cache_dir,
)
from src.weather.base import WeatherProvider, WeatherTargetWindow, parse_race_window, resolve_weather_target
from src.weather.registry import get_weather_provider

DEFAULT_GEMINI_MODEL = "gemini-3.6-flash"
FALLBACK_GEMINI_MODELS = ("gemini-3.5-flash", "gemini-3.7-flash", "gemini-3.8-flash")
MAX_DOC_CHARS_PER_FILE = 18000
MAX_TOOL_ROUNDS = 8
HTTP_RETRY_ATTEMPTS = 2

_PHASE_GUIDANCE: dict[BriefingPhase, str] = {
    "pre_regatta": (
        "PHASE: PRE-REGATTA BRIEFING (before the regatta starts).\n"
        "- NO races have been sailed yet. Do NOT include any race results, standings, or references to completed races. "
        "Leave results_recap empty ([]) and describe every scheduled race day as upcoming/planned.\n"
        "- Summarize the entire regatta/series: dates, all scheduled race days, venue with exact decimal lat/lon, "
        "organizing authority, eligible classes, and scoring/throwout rules.\n"
        "- FLEET SUMMARY: Always call get_fleet_entries to summarize the fleet being sailed in—populate fleet_summary "
        "with the class name, total boats entered, starting sequence slot, a concise overview of the fleet/clubs, "
        "and the list of entered boats (sail number, boat name, skipper, yacht club).\n"
        "- COURSES & MARKS: Call get_course_diagrams and inspect course documents (e.g., SI Attachment B) to populate "
        "course_info with the racing area, course announcement procedure, marks list, course descriptions, and diagrams.\n"
        "- Highlight critical Notice of Race (NOR), Sailing Instructions (SI), and Amendment rules racers must know "
        "before Day 1 (safety/PFD/crew requirements, sail/pole restrictions, VHF channels, check-in, shore signals, "
        "starting/finishing lines, docking/lunch/social logistics, and penalty/protest procedures).\n"
        "- Provide a clear pre-regatta preparation checklist in action_items.\n"
        "- Call get_regatta_overview, get_event_documents, get_fleet_entries, get_course_diagrams, "
        "resolve_venue_coordinates, and get_daily_regatta_weather."
    ),
    "pre_day": (
        "PHASE: MORNING / PRE-DAY BRIEFING (planning logistics and race strategy for the upcoming race day).\n"
        "- RACE DAY SUMMARY (executive_summary): Focus STRICTLY on TODAY's upcoming race day (today's schedule, "
        "warning time, expected races, venue/course area, and key race-day rules). Do NOT put a recap of previous "
        "day(s) racing or standings inside executive_summary.\n"
        "- PREVIOUS DAY SUMMARY & PRIOR FEEDBACK (previous_day_summary, competitor_feedback): On Day 1, NO races "
        "have been sailed yet—leave previous_day_summary empty (\"\"), results_recap empty ([]), and "
        "competitor_feedback null; you MAY call get_fleet_entries to understand the entered fleet and identify "
        "notable competitors to watch on the water (while still leaving fleet_summary null). On Day N (Day 2 or "
        "later), call get_race_results AND get_competitor_feedback to incorporate entering standings, competitor "
        "watch candidates, and ALL previous completed days' on-water competitor feedback (Days 1 through N-1 ONLY) "
        "into previous_day_summary, competitor_feedback, strategic_considerations, and today's action_items.\n"
        "- STRATEGIC CONSIDERATIONS (strategic_considerations): Gather forecast weather, NOAA tides/currents, "
        "course layout, boat tuning (when linked), prior-day feedback (Day 2+), and competitor standings/entries so "
        "Stage 2 can deliver a coach-authored Written Race Plan (Start Strategy, Beat Plan, Run Plan), 3-5 controllable "
        "Process Goals (no finish-place targets), and prioritized Boats to Watch on the water.\n"
        "- FLEET SUMMARY: Do NOT include an Entered Fleet Summary on pre_day briefings (leave fleet_summary null).\n"
        "- COURSES, MARKS & DIAGRAMS (CRITICAL): Always call get_course_diagrams and carefully read any course "
        "attachments (such as SI Attachment B - Courses / Course Diagrams). Populate course_info thoroughly with "
        "course_area, course_selection_procedure, a complete marks_list (mark ID, description, location/coordinates, "
        "rounding note), course_descriptions for the courses that may be sailed, and diagram_images.\n"
        "- Focus sharply on what the skipper and crew need for THIS target race day: harbor/dock-out planning, "
        "VHF channel and announcement times, first warning signal, number of scheduled races, time limits, "
        "safety/PFD compliance, lunch/docking between races, and any active NOR/SI amendments.\n"
        "- Always call get_regatta_overview, get_event_documents, get_course_diagrams, and resolve_venue_coordinates.\n"
        "- Provide an ordered, practical dock-out checklist in action_items."
    ),
    "end_of_day": (
        "PHASE: END-OF-DAY RECAP BRIEFING (after racing finishes for the day).\n"
        "- ALWAYS call get_race_results (which parses saved cumulative results HTML/Markdown and computes "
        "deterministic race_analytics), get_competitor_feedback, get_pre_race_plan (to load Day N's saved "
        "morning written race plan and process goals), and get_race_telemetry (when declared, to load this boat's "
        "Vakaros GPS/IMU race tracks, leg splits, maneuvers, and drift metrics) alongside get_regatta_overview, "
        "get_event_documents, and resolve_venue_coordinates.\n"
        "- RESULTS, RACE IMPACT & FEEDBACK RULE: Summarize cumulative standings through THIS race day (Days 1 "
        "through Day N)—for example, Day 1 post-race includes Day 1 results; Day 2 post-race includes cumulative "
        "Day 1 and Day 2 results. Use the deterministic `race_analytics` returned by get_race_results to explain "
        "how EACH RACE SAILED TODAY impacted overall division standings (race winners, podium/lead changes, "
        "biggest movers, point spread, and throwout activation/changes), and—when a target boat is configured—"
        "how today's races impacted the target boat's position, net points, throwout status, and gaps to boats "
        "immediately ahead and behind. When a throwout column (`TO`, e.g. `[15.0]`) is present, `Total` already "
        "reflects the dropped race—explicitly note active throwouts in standings summaries. Never include results "
        "or feedback from Day N+1 or later. When competitor feedback for Day N is available, incorporate key "
        "on-water observations and takeaways directly into executive_summary (Race Day Summary) AND populate the "
        "dedicated competitor_feedback debrief section.\n"
        "- OMIT PRE-RACE PLANNING SECTIONS: Do NOT include Course, Marks & Diagrams (leave course_info null), "
        "do NOT include Strategic Considerations (leave strategic_considerations null), and do NOT include Race "
        "Logistics for Planning (leave next_day_logistics planning lists empty).\n"
        "- Highlight time-sensitive post_race_deadlines from the SIs (protest filing deadline & submission email/form, "
        "scoring penalty acknowledgement deadline, scoring inquiry process, hearing schedule posting time).\n"
        "- Provide a concise next_day_preview (or final awards/wrap-up if this is the last scheduled race day) "
        "and post-race action_items."
    ),
}


def _resolve_tidal_target(
    request: BriefingRequest,
    race_days: list[RaceDaySchedule],
) -> tuple[str | None, str | None]:
    """Determine (target_race_date, first_warning_time) for NOAA tide/current retrieval.

    Unlike OpenWeatherMap's 48-hour forecast cap, NOAA harmonic tide/current predictions
    work for any scheduled race date:
    - pre_day: target race day
    - pre_regatta: omitted (no Tactical Tide & Current Brief on pre_regatta briefings)
    - end_of_day: next scheduled race day (lookahead), if one exists
    """
    ordered = sorted([rd for rd in race_days if rd.date], key=lambda r: (r.date, r.day_number))

    def _find_day(day_num: int | None, date_str: str | None) -> RaceDaySchedule | None:
        if day_num is not None:
            for rd in ordered:
                if rd.day_number == day_num:
                    return rd
        if date_str:
            for rd in ordered:
                if rd.date == date_str:
                    return rd
        return None

    if request.phase == "pre_day":
        matched = _find_day(request.day_number, request.target_date)
        return (
            request.target_date or (matched.date if matched else None),
            matched.first_warning_time if matched else None,
        )

    if request.phase == "pre_regatta":
        return None, None

    # end_of_day: look ahead to next scheduled race day, if any
    if request.day_number is not None:
        for rd in ordered:
            if rd.day_number > request.day_number:
                return rd.date, rd.first_warning_time
    elif request.target_date:
        for rd in ordered:
            if rd.date > request.target_date:
                return rd.date, rd.first_warning_time
    return None, None


def _lookup_prior_races_completed(
    regatta_dir: Path,
    day_number: int | None,
    boat_name: str | None = None,
    *,
    include_same_day_pre: bool = True,
) -> tuple[dict[str, int], int | None]:
    """Look up how many races were already completed before `day_number` to identify today's races.

    Returns `(prior_races_by_division, default_prior_races)`:
    - Day 1 -> `({}, 0)` so all completed races are deterministically marked as today's races.
    - Day N > 1 -> inspects the prior day's saved briefing JSON (`day_{N-1:02d}_*_end_of_day.json`,
      falling back to `day_{N:02d}_*_pre_day.json` when `include_same_day_pre=True`) in the boat's
      briefing folder, then root `briefings/`, then sibling boat folders (reading only public
      `division` + `races_completed`).
    """
    if day_number is None:
        return {}, None
    if day_number <= 1:
        return {}, 0

    briefings_dir = regatta_dir / "briefings"
    if not briefings_dir.is_dir():
        return {}, None

    search_dirs: list[Path] = []
    if boat_name:
        boat_dir = briefings_dir / boat_folder_slug(boat_name)
        if boat_dir.is_dir():
            search_dirs.append(boat_dir)
    search_dirs.append(briefings_dir)
    for child in sorted(briefings_dir.iterdir()):
        if child.is_dir() and not child.name.startswith((".", "_")) and child not in search_dirs:
            search_dirs.append(child)

    patterns: tuple[str, ...] = (
        (
            f"day_{day_number - 1:02d}_*_end_of_day.json",
            f"day_{day_number:02d}_*_pre_day.json",
        )
        if include_same_day_pre
        else (f"day_{day_number - 1:02d}_*_end_of_day.json",)
    )
    prior_counts: dict[str, int] = {}
    for pat in patterns:
        for sdir in search_dirs:
            for jf in sorted(sdir.glob(pat)):
                try:
                    data = json.loads(jf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                for div_rec in data.get("results_recap") or []:
                    div_name = str(div_rec.get("division") or "").strip()
                    rc = div_rec.get("races_completed")
                    if div_name and isinstance(rc, int) and rc > 0:
                        prior_counts.setdefault(div_name, rc)
                if prior_counts:
                    return prior_counts, None

    return prior_counts, None


def _has_strategic_considerations_content(sc: dict[str, Any] | None) -> bool:
    """Return True if a serialized strategic_considerations dict carries any non-empty coaching content."""
    if not isinstance(sc, dict):
        return False
    if str(sc.get("coach_overview") or "").strip():
        return True
    for list_key in (
        "process_goals",
        "start_strategy",
        "beat_plan",
        "run_plan",
        "weather_strategy",
        "boats_to_watch",
    ):
        if sc.get(list_key):
            return True
    return False


def _load_same_day_pre_race_plan(
    regatta_dir: Path,
    day_number: int | None,
    target_date: str | None = None,
    boat_name: str | None = None,
) -> dict[str, Any]:
    """Deterministically load Day N's saved pre_day written race plan with strict per-boat isolation.

    Lookup rules:
    - Boat-specific (`boat_name` set):
      1. Search `regatta_dir / "briefings" / boat_folder_slug(boat_name)` first.
      2. Fall back to `regatta_dir / "briefings"` root ONLY if the matched JSON has
         `boat_name_focus` matching `boat_name` (normalized) or `None`/blank.
      3. Never inspect sibling boat subfolders.
    - Boat-agnostic (`boat_name` is None/blank):
      1. Search `regatta_dir / "briefings"` root ONLY, ignoring files tagged with a specific
         `boat_name_focus`.
    """
    empty_payload: dict[str, Any] = {
        "available": False,
        "source_pre_day_file": "",
        "strategic_considerations": None,
        "has_process_goals": False,
        "weather_headline": "",
        "weather_wind_summary": "",
    }
    clean_date = (target_date or "").strip()
    clean_boat = (boat_name or "").strip()
    if (day_number is None and not clean_date) or not clean_boat:
        return empty_payload

    briefings_dir = regatta_dir / "briefings"
    if not briefings_dir.is_dir():
        return empty_payload

    target_boat_norm = normalize_alnum(clean_boat)

    search_dirs: list[Path] = []
    boat_dir = briefings_dir / boat_folder_slug(clean_boat)
    if boat_dir.is_dir():
        search_dirs.append(boat_dir)
    search_dirs.append(briefings_dir)

    pattern_tiers: list[tuple[str, ...]] = []
    if day_number is not None and clean_date:
        pattern_tiers.append((f"day_{day_number:02d}_{clean_date}_pre_day.json",))
    if day_number is not None:
        pattern_tiers.append(
            (
                f"day_{day_number:02d}_*_pre_day.json",
                f"day_{day_number:02d}_pre_day.json",
            )
        )
    if clean_date:
        pattern_tiers.append((f"*_{clean_date}_pre_day.json",))

    for sdir in search_dirs:
        seen_paths: set[Path] = set()
        for tier in pattern_tiers:
            candidates: list[Path] = []
            for pat in tier:
                for jf in sorted(sdir.glob(pat)):
                    if jf.is_file() and jf not in seen_paths:
                        seen_paths.add(jf)
                        candidates.append(jf)
            for jf in candidates:
                try:
                    data = json.loads(jf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(data, dict) or data.get("phase") != "pre_day":
                    continue
                file_focus = str(data.get("boat_name_focus") or "").strip()
                file_focus_norm = normalize_alnum(file_focus) if file_focus else ""
                if clean_boat:
                    # Boat-specific lookup: accept only matching boat or shared (untagged) root files
                    if file_focus_norm and file_focus_norm != target_boat_norm:
                        continue
                else:
                    # Boat-agnostic lookup: strictly ignore any boat-tagged file
                    if file_focus_norm:
                        continue

                sc = data.get("strategic_considerations")
                if not _has_strategic_considerations_content(sc):
                    continue

                process_goals = [
                    str(g).strip()
                    for g in (sc.get("process_goals") or [])
                    if str(g).strip()
                ]
                wb = data.get("weather_briefing") or {}
                weather_headline = (
                    str(wb.get("headline_summary") or "").strip()
                    if isinstance(wb, dict)
                    else ""
                )
                wind_bits = (
                    [
                        str(wb.get(k) or "").strip()
                        for k in ("wind_range_kts", "dominant_wind_dir")
                        if str(wb.get(k) or "").strip()
                    ]
                    if isinstance(wb, dict)
                    else []
                )
                return {
                    "available": True,
                    "source_pre_day_file": jf.name,
                    "strategic_considerations": sc,
                    "has_process_goals": bool(process_goals),
                    "weather_headline": weather_headline,
                    "weather_wind_summary": " · ".join(wind_bits),
                }

    return empty_payload


def _finalize_plan_execution_review(
    briefing: RegattaBriefing,
    pre_race_plan: dict[str, Any] | None,
) -> None:
    """Deterministically enforce plan_execution_review gating, source_pre_day_file, and goal coverage."""
    if (
        briefing.phase != "end_of_day"
        or not (briefing.boat_name_focus or "").strip()
        or not pre_race_plan
        or not pre_race_plan.get("available")
    ):
        briefing.plan_execution_review = None
        return

    if briefing.plan_execution_review is None:
        briefing.plan_execution_review = PlanExecutionReview()

    review = briefing.plan_execution_review
    review.source_pre_day_file = str(pre_race_plan.get("source_pre_day_file") or "")

    sc = pre_race_plan.get("strategic_considerations") or {}
    morning_goals = [
        str(g).strip()
        for g in (sc.get("process_goals") or [])
        if str(g).strip()
    ]
    if not morning_goals:
        # Legacy Spec 007 pre_day JSON had no morning process_goals; never fabricate scorecard entries.
        review.process_goal_checks = []
        return

    existing_checks = list(review.process_goal_checks or [])
    existing_norms = [normalize_alnum(chk.goal) for chk in existing_checks]
    for goal_text in morning_goals:
        g_norm = normalize_alnum(goal_text)
        matched = any(
            en and g_norm and (en == g_norm or en in g_norm or g_norm in en)
            for en in existing_norms
        )
        if not matched:
            existing_checks.append(
                ProcessGoalCheck(
                    goal=goal_text,
                    status="unobserved",
                    assessment=(
                        "Not addressed in today's debrief notes — ask the crew during post-race "
                        "debrief how execution went on this process goal."
                    ),
                )
            )
            existing_norms.append(g_norm)
    review.process_goal_checks = existing_checks


def _format_rank_ordinal(n: int) -> str:
    if 10 <= (n % 100) <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _format_target_boat_race_fallback(tb_race: dict[str, Any]) -> str:
    b_name = tb_race.get("boat_name") or "Target boat"
    r_label = tb_race.get("race_label") or "this race"
    fin = tb_race.get("finish_raw") or "—"
    r_before = tb_race.get("gross_rank_before")
    r_after = tb_race.get("gross_rank_after")
    delta = tb_race.get("gross_rank_delta")
    is_to = bool(tb_race.get("is_current_throwout"))

    parts = [f"{b_name} scored {fin} in {r_label}"]
    if r_before is not None and r_after is not None:
        if delta and delta > 0:
            parts.append(f"climbing from {_format_rank_ordinal(r_before)} to {_format_rank_ordinal(r_after)} gross")
        elif delta and delta < 0:
            parts.append(f"slipping from {_format_rank_ordinal(r_before)} to {_format_rank_ordinal(r_after)} gross")
        else:
            parts.append(f"holding {_format_rank_ordinal(r_after)} gross")
    elif r_after is not None:
        parts.append(f"sitting {_format_rank_ordinal(r_after)} gross")

    sentence = ", ".join(parts) + "."
    if is_to:
        sentence += " This score is currently dropped as the boat's throwout."
    else:
        sentence += " This result counts toward the cumulative net score."
    return sentence


def _format_overall_race_fallback(rp: dict[str, Any]) -> str:
    r_label = rp.get("race_label") or "Race"
    rivals = rp.get("nearby_rival_race_results") or []
    podium = rp.get("podium") or []
    movers = rp.get("notable_movers") or []
    bits: list[str] = []
    if rivals:
        rival_bits = [
            f"{rv['boat_name']} ({rv['race_finish']}, {_format_rank_ordinal(rv['official_pos'])} overall)"
            for rv in rivals[:3]
        ]
        bits.append(f"Direct rivals in {r_label}: " + ", ".join(rival_bits) + ".")
    if podium:
        top_str = ", ".join(f"{p['boat_name']} ({p['finish']})" for p in podium[:3])
        bits.append(f"Race podium: {top_str}.")
    elif movers:
        m = movers[0]
        verb = "climbed" if m.get("rank_delta", 0) > 0 else "dropped"
        bits.append(
            f"{m['boat_name']} {verb} from {_format_rank_ordinal(m['rank_before'])} "
            f"to {_format_rank_ordinal(m['rank_after'])} gross ({m['race_finish']})."
        )
    return " ".join(bits) or f"{r_label} updated cumulative division standings."


def _format_target_boat_day_fallback(day_summary: dict[str, Any]) -> str:
    b_name = day_summary.get("boat_name") or "Target boat"
    ent_rank = day_summary.get("entering_rank_gross")
    ent_pts = day_summary.get("entering_points_gross")
    cur_pos = day_summary.get("current_pos")
    cur_net = day_summary.get("current_net_points")
    finishes = day_summary.get("today_finishes") or []
    fin_txt = ", ".join(f"{f['race_label']}: {f['finish_raw']}" for f in finishes if f.get("finish_raw"))

    parts: list[str] = []
    if ent_rank is not None and cur_pos is not None:
        ent_pts_s = f" ({ent_pts} pts)" if ent_pts is not None else ""
        parts.append(
            f"{b_name} entered the day in {_format_rank_ordinal(ent_rank)}{ent_pts_s} and finished in "
            f"{_format_rank_ordinal(cur_pos)} overall with {cur_net} net pts"
            + (f" ({fin_txt})" if fin_txt else "")
            + "."
        )
    elif cur_pos is not None:
        parts.append(
            f"{b_name} sits {_format_rank_ordinal(cur_pos)} overall with {cur_net} net pts"
            + (f" ({fin_txt})" if fin_txt else "")
            + "."
        )

    dropped_lbl = day_summary.get("dropped_race_label")
    dropped_score = day_summary.get("dropped_score")
    if dropped_lbl and dropped_score is not None:
        burn_note = " (throwout burned; all future scores count)" if day_summary.get("throwout_burned") else ""
        parts.append(f"Active throwout drops {dropped_lbl} ({dropped_score} pts){burn_note}.")

    ahead = day_summary.get("boat_ahead")
    behind = day_summary.get("boat_behind")
    gap_bits: list[str] = []
    if ahead:
        if ahead.get("tied"):
            gap_bits.append(f"tied on net points with {_format_rank_ordinal(ahead['pos'])} {ahead['boat_name']}")
        else:
            gap_bits.append(f"{ahead['gap_points']} pts behind {_format_rank_ordinal(ahead['pos'])} {ahead['boat_name']}")
    if behind:
        if behind.get("tied"):
            gap_bits.append(f"tied on net points ahead of {_format_rank_ordinal(behind['pos'])} {behind['boat_name']}")
        else:
            gap_bits.append(f"{behind['gap_points']} pts ahead of {_format_rank_ordinal(behind['pos'])} {behind['boat_name']}")
    if gap_bits:
        parts.append(f"{b_name} sits " + " and ".join(gap_bits) + ".")
    return " ".join(parts)


def _backfill_end_of_day_race_impact(
    briefing: RegattaBriefing,
    results_payload: dict[str, Any] | None,
    boat_name: str | None,
) -> None:
    """Deterministically ensure end_of_day results_recap includes per-race and target-boat impact."""
    if briefing.phase != "end_of_day" or not results_payload or not briefing.results_recap:
        return
    divs_by_norm: dict[str, dict[str, Any]] = {}
    for d in results_payload.get("divisions") or []:
        name = str(d.get("division") or "")
        if name:
            divs_by_norm[_normalize_class_key(name)] = d

    for div_summary in briefing.results_recap:
        div_data = divs_by_norm.get(_normalize_class_key(div_summary.division))
        if div_data is None and len(divs_by_norm) == 1:
            div_data = next(iter(divs_by_norm.values()))
        if not div_data:
            continue
        ra = div_data.get("race_analytics") or {}
        progression = ra.get("race_progression") or []
        if not progression:
            continue
        today_nums = ra.get("today_race_numbers")
        target_races = (
            [rp for rp in progression if rp.get("race_number") in today_nums]
            if today_nums
            else progression
        )
        if not target_races:
            target_races = progression

        # 1. Backfill race_by_race_impact if omitted completely
        if not div_summary.race_by_race_impact:
            div_summary.race_by_race_impact = [
                RaceImpactNote(
                    race_label=str(rp.get("race_label") or f"Race {rp.get('race_number')}"),
                    overall_impact=_format_overall_race_fallback(rp),
                    target_boat_impact=(
                        _format_target_boat_race_fallback(rp["target_boat_race"])
                        if boat_name and rp.get("target_boat_race")
                        else None
                    ),
                )
                for rp in target_races
            ]
        elif boat_name:
            # Ensure every RaceImpactNote includes target_boat_impact when a target boat is matched
            rp_by_label = {
                str(rp.get("race_label") or "").strip().lower(): rp for rp in progression
            }
            rp_by_num = {rp.get("race_number"): rp for rp in progression}
            for idx, note in enumerate(div_summary.race_by_race_impact):
                if note.target_boat_impact and note.target_boat_impact.strip():
                    continue
                matched_rp = rp_by_label.get(note.race_label.strip().lower())
                if matched_rp is None:
                    digits = "".join(ch for ch in note.race_label if ch.isdigit())
                    if digits:
                        matched_rp = rp_by_num.get(int(digits))
                if matched_rp is None and idx < len(target_races):
                    matched_rp = target_races[idx]
                if matched_rp and matched_rp.get("target_boat_race"):
                    note.target_boat_impact = _format_target_boat_race_fallback(
                        matched_rp["target_boat_race"]
                    )

        # 2. Backfill target_boat_day_impact if omitted for a configured target boat
        if boat_name and not (div_summary.target_boat_day_impact and div_summary.target_boat_day_impact.strip()):
            day_summary = ra.get("target_boat_day_summary")
            if day_summary:
                div_summary.target_boat_day_impact = _format_target_boat_day_fallback(day_summary)


def _derive_tidal_window_hhmm(
    race_date: str | None,
    first_warning_time: str | None,
    timezone_name: str = "America/New_York",
) -> tuple[str, str]:
    """Return local (window_start, window_end) HH:MM strings anchored at first warning (warning..+4h),
    defaulting to 09:00-16:30 when warning time is unknown."""
    if race_date and first_warning_time:
        try:
            w_start, w_end, warn_dt = parse_race_window(
                race_date,
                timezone_name,
                first_warning_time,
                hours_before=0,
                hours_after=4,
            )
            if warn_dt is not None:
                return w_start.strftime("%H:%M"), w_end.strftime("%H:%M")
        except Exception:
            pass
    return "09:00", "16:30"


def _build_tool_declarations(
    include_results: bool = True,
    include_fleet_entries: bool = True,
    include_weather: bool = False,
    include_daily_weather: bool = False,
    include_tides: bool = False,
    include_course_diagrams: bool = True,
    include_feedback: bool = False,
    include_boat_tuning: bool = False,
    include_pre_race_plan: bool = False,
    include_telemetry: bool = False,
) -> types.Tool:
    """Declare deterministic regatta research tools for Gemini Function Calling."""
    declarations = [
        types.FunctionDeclaration(
            name="get_regatta_overview",
            description=(
                "Fetch regatta metadata, event page URL, official notice board highlights, "
                "and the list of available NOR/SI/Amendment documents for the active regatta."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {},
            },
        ),
        types.FunctionDeclaration(
            name="get_event_documents",
            description=(
                "Read the converted Markdown contents of Notice of Race (NOR), Sailing Instructions (SI), "
                "and Amendments, plus any geographic coordinates extracted directly from the documents "
                "(already normalized to signed decimal degrees)."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "categories": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["NOR", "SI", "AMENDMENT", "OTHER"]},
                        "description": "Optional list of document categories to filter by. Omit to read all documents.",
                    }
                },
            },
        ),
        types.FunctionDeclaration(
            name="resolve_venue_coordinates",
            description=(
                "Resolve a venue, yacht club, or racing area name into signed decimal latitude and longitude. "
                "Checks extracted NOR/SI document coordinates first and falls back to OpenStreetMap Nominatim geocoding."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "venue_query": {
                        "type": "string",
                        "description": (
                            "Concise venue and city/state query (e.g., 'Annapolis Yacht Club, Annapolis, MD' or "
                            "'Sarasota Sailing Squadron, Sarasota, FL'). Avoid county names, 'City of ...' prefixes, or ZIP codes."
                        ),
                    }
                },
                "required": ["venue_query"],
            },
        ),
    ]
    if include_course_diagrams:
        declarations.insert(
            2,
            types.FunctionDeclaration(
                name="get_course_diagrams",
                description=(
                    "Extract and render course diagram / chart PDFs (such as SI Attachment B - Course Diagrams) "
                    "into PNG images and return their titles and relative image paths for embedding in the briefing."
                ),
                parameters_json_schema={
                    "type": "object",
                    "properties": {},
                },
            ),
        )
    if include_weather:
        declarations.append(
            types.FunctionDeclaration(
                name="get_weather_forecast",
                description=(
                    "Fetch the OpenWeatherMap One Call API 4.0 sailing weather forecast timeline "
                    "(15-minute step for pre-race briefings; 1-hour step for end-of-day next-day lookahead) "
                    "including wind speed & gusts in knots, wind direction in true degrees + cardinal, visibility in nm, "
                    "temperature in F/C, general weather conditions, and active official alerts for the race window. "
                    "Call resolve_venue_coordinates first so you can pass exact signed decimal latitude and longitude."
                ),
                parameters_json_schema={
                    "type": "object",
                    "properties": {
                        "latitude": {
                            "type": "number",
                            "description": "Signed decimal latitude of the racing venue (e.g., 38.97396).",
                        },
                        "longitude": {
                            "type": "number",
                            "description": "Signed decimal longitude of the racing venue (e.g., -76.48529).",
                        },
                        "target_date": {
                            "type": "string",
                            "description": "ISO race date (YYYY-MM-DD) for the forecast.",
                        },
                        "timezone": {
                            "type": "string",
                            "description": "IANA timezone name (e.g., 'America/New_York').",
                        },
                        "first_warning_time": {
                            "type": "string",
                            "description": "Scheduled first warning time in local time (e.g., '12:00 EST'), if known.",
                        },
                    },
                    "required": ["latitude", "longitude"],
                },
            )
        )
    if include_daily_weather:
        declarations.append(
            types.FunctionDeclaration(
                name="get_daily_regatta_weather",
                description=(
                    "Fetch OpenWeatherMap One Call API 4.0 daily aggregation weather data (timeline/1day: "
                    "daily temperature min/max/day, precipitation volume/probability, and wind speed/direction/gusts) "
                    "for all scheduled days of the regatta (up to 1.5 years ahead). Available ONLY for pre_regatta "
                    "briefings. Call resolve_venue_coordinates first so you can pass exact signed decimal lat/lon."
                ),
                parameters_json_schema={
                    "type": "object",
                    "properties": {
                        "latitude": {
                            "type": "number",
                            "description": "Signed decimal latitude of the racing venue (e.g., 27.33658).",
                        },
                        "longitude": {
                            "type": "number",
                            "description": "Signed decimal longitude of the racing venue (e.g., -82.53086).",
                        },
                        "dates": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional list of ISO race dates (YYYY-MM-DD); defaults to the regatta's scheduled race days.",
                        },
                        "timezone": {
                            "type": "string",
                            "description": "IANA timezone name (e.g., 'America/New_York').",
                        },
                    },
                    "required": ["latitude", "longitude"],
                },
            )
        )
    if include_tides:
        declarations.append(
            types.FunctionDeclaration(
                name="get_tidal_current_brief",
                description=(
                    "Fetch deterministic NOAA CO-OPS tidal predictions (High/Low MLLW), max/slack current turns "
                    "for the 2 nearest current prediction stations, hourly race-window current curves for Reference ('R') "
                    "stations, and live PORTS real-time current nowcast observations (if a meter is within 15 nm and "
                    "race_date is today). Call resolve_venue_coordinates first to obtain signed decimal lat/lon."
                ),
                parameters_json_schema={
                    "type": "object",
                    "properties": {
                        "lat": {
                            "type": "number",
                            "description": "Signed decimal latitude of the racing area (e.g., 38.9784).",
                        },
                        "lon": {
                            "type": "number",
                            "description": "Signed decimal longitude of the racing area (e.g., -76.4922).",
                        },
                        "race_date": {
                            "type": "string",
                            "description": "Target race date in YYYY-MM-DD or YYYYMMDD format (defaults to today).",
                        },
                        "window_start": {
                            "type": "string",
                            "description": "Local race window start time in HH:MM 24-hour format (default '09:00').",
                        },
                        "window_end": {
                            "type": "string",
                            "description": "Local race window end time in HH:MM 24-hour format (default '16:30').",
                        },
                    },
                    "required": ["lat", "lon"],
                },
            )
        )
    if include_fleet_entries:
        declarations.insert(
            2,
            types.FunctionDeclaration(
                name="get_fleet_entries",
                description=(
                    "Fetch the regatta Scratch Sheet / entry list of boats entered per division and the "
                    "Initial Starting Sequence (pure entry list with NO race results or scores)."
                ),
                parameters_json_schema={
                    "type": "object",
                    "properties": {
                        "division_filter": {
                            "type": "string",
                            "description": "Optional class/division filter (e.g., 'J/105'). Defaults to configured boat_class.",
                        }
                    },
                },
            ),
        )
    if include_results:
        declarations.insert(
            2,
            types.FunctionDeclaration(
                name="get_race_results",
                description=(
                    "Parse saved cumulative race results HTML/Markdown files to obtain division standings, "
                    "boat counts, completed race counts, active throwouts (TO), top boats, and deterministic "
                    "`race_analytics` (per-race podiums, rank progression, today's race numbers, target-boat "
                    "day impact & point gaps, and `boats_to_watch_candidates`) for already-completed race days."
                ),
                parameters_json_schema={
                    "type": "object",
                    "properties": {
                        "division_filter": {
                            "type": "string",
                            "description": "Optional class/division substring filter (e.g., 'J/105'). Omit for all divisions.",
                        }
                    },
                },
            ),
        )
    if include_feedback:
        declarations.append(
            types.FunctionDeclaration(
                name="get_competitor_feedback",
                description=(
                    "Read competitor on-water feedback and debrief notes stored in the regatta feedback/ folder. "
                    "For end_of_day briefings, returns Day N's competitor feedback; for Day 2+ pre_day briefings, "
                    "returns ALL previous completed race days' feedback (Days 1..N-1) chronologically."
                ),
                parameters_json_schema={
                    "type": "object",
                    "properties": {},
                },
            )
        )
    if include_boat_tuning:
        declarations.append(
            types.FunctionDeclaration(
                name="get_boat_tuning_setup",
                description=(
                    "Load the linked boat's configured tuning guide (converted from PDF) and deterministically match "
                    "its wind-speed bands, dynamic wind-driven sail/batten selection rules, and wind-pattern rules "
                    "(building/dying breeze, gusts/puffs, shifts, speed thresholds, sea state) against the race-window "
                    "weather forecast. Call get_weather_forecast FIRST when weather is available."
                ),
                parameters_json_schema={
                    "type": "object",
                    "properties": {},
                },
            )
        )
    if include_pre_race_plan:
        declarations.append(
            types.FunctionDeclaration(
                name="get_pre_race_plan",
                description=(
                    "Load Day N's saved morning pre_day written race plan (process goals, Start/Beat/Run strategy, "
                    "boats to watch, and forecasted weather headline) for this exact boat/regatta so the post-race "
                    "recap can measure actual execution against the morning plan."
                ),
                parameters_json_schema={
                    "type": "object",
                    "properties": {},
                },
            )
        )
    if include_telemetry:
        declarations.append(
            types.FunctionDeclaration(
                name="get_race_telemetry",
                description=(
                    "Load and analyze this boat's Vakaros Atlas GPS/IMU race telemetry CSV for Day N "
                    "(strictly per-boat isolated). Returns detected races, matched courses, mark roundings, "
                    "leg-by-leg SOG/heel/trim/drift (COG-HDG) splits, start-window execution, and maneuver "
                    "(tack/gybe) speed-loss analytics."
                ),
                parameters_json_schema={
                    "type": "object",
                    "properties": {},
                },
            )
        )
    return types.Tool(function_declarations=declarations)


class BriefingToolContext:
    """Deterministic Python tool backend exposed to Gemini via Function Calling."""

    def __init__(
        self,
        regatta: RegattaInput,
        provider: RegattaProvider,
        regatta_dir: Path,
        refresh: bool = False,
        progress: ProgressReporter | None = None,
        allow_results: bool = True,
        results_through_day: int | None = None,
        max_races_cap: int | None = None,
        weather_provider: WeatherProvider | None = None,
        weather_target: WeatherTargetWindow | None = None,
        race_days: list[RaceDaySchedule] | None = None,
        tide_fetcher: Callable[..., dict[str, Any]] | None = None,
        tidal_target_date: str | None = None,
        tidal_first_warning: str | None = None,
        as_of: datetime | None = None,
        phase: BriefingPhase = "pre_regatta",
        day_number: int | None = None,
        target_date: str | None = None,
        boats_dir: Path = DEFAULT_BOATS_DIR,
        boat_config: BoatConfig | None = None,
        boat_config_path: Path | None = None,
        tuning_client: Any | None = None,
        tuning_model: str | None = None,
        telemetry_file: Path | None = None,
        race_day_first_warning: str | None = None,
    ) -> None:
        self.regatta = regatta
        self.provider = provider
        self.regatta_dir = regatta_dir
        self.refresh = refresh
        self.progress = progress or ProgressReporter(quiet=True)
        self.allow_results = allow_results
        self.results_through_day = results_through_day
        self.max_races_cap = max_races_cap
        self.weather_provider = weather_provider
        self.weather_target = weather_target
        self.race_days: list[RaceDaySchedule] = list(race_days or [])
        self.tide_fetcher = tide_fetcher or fetch_noaa_tidal_current_brief
        self.tidal_target_date = tidal_target_date
        self.tidal_first_warning = tidal_first_warning
        self.as_of = as_of
        self.phase = phase
        self.day_number = day_number
        self.target_date = target_date
        self.boats_dir = boats_dir
        self.boat_config = boat_config
        self.boat_config_path = boat_config_path
        self.tuning_client = tuning_client
        self.tuning_model = tuning_model
        self.telemetry_file = telemetry_file
        self.race_day_first_warning = race_day_first_warning
        self.sources_used: list[str] = []
        self.warnings: list[str] = []
        self.tool_calls_log: list[dict[str, Any]] = []
        self._doc_coordinates: list[CoordinateMatch] = []
        self._resolved_coords: tuple[float, float] | None = None
        self._resolved_venue_city: str = ""
        self._course_diagrams: list[CourseDiagramRef] = []
        self._weather_briefing: WeatherBriefing | None = None
        self._weather_attempted = False
        self._daily_weather: DailyWeatherBriefing | None = None
        self._daily_weather_attempted = False
        self._weather_unavailable_reason: str = (
            weather_target.skip_reason
            if weather_target is not None and not weather_target.eligible and weather_target.skip_reason
            else ""
        )
        self._tidal_current_briefing: TidalCurrentBriefing | None = None
        self._tides_attempted = False
        self._feedback_payload: dict[str, Any] | None = None
        self._feedback_attempted = False
        self._pre_race_plan_payload: dict[str, Any] | None = None
        self._pre_race_plan_attempted = False
        self._race_telemetry_briefing: RaceTelemetryBriefing | None = None
        self._telemetry_attempted = False
        self._results_payload: dict[str, Any] | None = None
        self._boat_setup_briefing: BoatSetupBriefing | None = None
        self._boat_setup_attempted = False
        self._boat_setup_matched_with_weather = False
        self._docs_loaded = False
        self._docs_cache = None

    def _add_source(self, source: str) -> None:
        if source and source not in self.sources_used:
            self.sources_used.append(source)

    def _add_warning(self, warning: str) -> None:
        if warning and warning not in self.warnings:
            self.warnings.append(warning)

    def _load_docs(self):
        if not self._docs_loaded:
            self._docs_cache = self.provider.ensure_documents(
                self.regatta, self.regatta_dir, refresh=self.refresh
            )
            self._docs_loaded = True
            for err in self._docs_cache.errors:
                self._add_warning(err)
        return self._docs_cache

    def get_regatta_overview(self) -> dict[str, Any]:
        cache_hit = (not self.refresh) and (self.regatta_dir / "overview.json").exists()
        if self.provider.provider_name == "manual":
            mode_txt = "manual local overview"
        else:
            mode_txt = "cached overview" if cache_hit else f"scraping {self.provider.provider_name} event page"
        with self.progress.status(f"Tool get_regatta_overview ({mode_txt})..."):
            meta = self.provider.fetch_event_overview(
                self.regatta, self.regatta_dir, refresh=self.refresh
            )
            doc_result = self._load_docs()
        self._add_source(f"{self.provider.provider_name} event page: {meta.event_url}")
        for w in meta.warnings:
            self._add_warning(w)

        return {
            "regatta_id": self.regatta.regatta_id,
            "regatta_name": self.regatta.name,
            "provider": self.provider.provider_name,
            "event_url": meta.event_url,
            "boat_class_focus": self.regatta.boat_class,
            "boat_name_focus": self.regatta.boat_name,
            "page_title": meta.page_title,
            "raw_header_text": meta.raw_header_text,
            "notices": meta.notices,
            "available_documents": [
                {
                    "title": d.title,
                    "category": d.category,
                    "source_url": d.source_url,
                    "file": d.md_path.name if d.md_path else "",
                }
                for d in doc_result.documents
            ],
            "warnings": meta.warnings + doc_result.errors,
        }

    def get_event_documents(self, categories: list[str] | None = None) -> dict[str, Any]:
        with self.progress.status("Tool get_event_documents (loading NOR/SI/Amendments)..."):
            doc_result = self._load_docs()
            allowed = {c.upper() for c in categories} if categories else None
            docs_payload: list[dict[str, Any]] = []
            extracted_coords: list[CoordinateMatch] = []

            for doc in doc_result.documents:
                if allowed and doc.category.upper() not in allowed:
                    continue
                if not doc.md_path or not doc.md_path.exists():
                    continue
                text = doc.md_path.read_text(encoding="utf-8", errors="replace")
                coords = extract_coordinates_from_text(text)
                extracted_coords.extend(coords)

                truncated = False
                if len(text) > MAX_DOC_CHARS_PER_FILE:
                    text = text[:MAX_DOC_CHARS_PER_FILE] + "\n\n...[truncated]..."
                    truncated = True

                self._add_source(f"Document ({doc.category}): {doc.title}")
                docs_payload.append(
                    {
                        "title": doc.title,
                        "category": doc.category,
                        "source_url": doc.source_url,
                        "truncated": truncated,
                        "content": text,
                    }
                )

            self._doc_coordinates = extracted_coords
        return {
            "regatta_id": self.regatta.regatta_id,
            "documents_count": len(docs_payload),
            "documents": docs_payload,
            "extracted_coordinates": [c.model_dump() for c in extracted_coords],
            "warnings": doc_result.errors,
        }

    def get_race_results(self, division_filter: str | None = None) -> dict[str, Any]:
        if not self.allow_results:
            return {
                "results_excluded": True,
                "reason": "No race results are permitted before Day 1 racing completes.",
                "divisions_returned": 0,
                "divisions": [],
                "warnings": [],
            }
        results_dir = self.regatta_dir / "results"
        if self.provider.provider_name == "manual":
            mode_txt = "ingesting manual local results"
        else:
            has_html = any(
                p.suffix.lower() in (".html", ".htm") and not p.name.lower().endswith("_debug.html")
                for p in (results_dir.iterdir() if results_dir.exists() else [])
                if p.is_file()
            )
            mode_txt = "parsing saved HTML results" if has_html else "reading cached results"
        with self.progress.status(f"Tool get_race_results ({mode_txt})..."):
            results = self.provider.ensure_results(
                self.regatta, self.regatta_dir, refresh=self.refresh
            )
        # Always prioritize the configured boat_class when set in regattas.csv / CLI
        effective_filter = self.regatta.boat_class or division_filter
        results_src_label = (
            "saved HTML cumulative results"
            if self.provider.provider_name == "yachtscoring"
            else f"{self.provider.provider_name} cumulative results"
        )
        self._add_source(f"{results_src_label}: {results.results_url}")
        prior_map: dict[str, int] = {}
        default_prior: int | None = None
        effective_max_races = self.max_races_cap
        if self.phase == "end_of_day":
            prior_map, default_prior = _lookup_prior_races_completed(
                self.regatta_dir,
                self.day_number,
                boat_name=self.regatta.boat_name,
            )
        elif self.phase == "pre_day" and self.day_number and self.day_number > 1:
            # Causally cap Day N pre_day entering standings to Day N-1's completed race count when known
            # so regenerating Day N pre_day after Day N is sailed never leaks Day N's race scores.
            prev_map, _ = _lookup_prior_races_completed(
                self.regatta_dir,
                self.day_number,
                boat_name=self.regatta.boat_name,
                include_same_day_pre=False,
            )
            if prev_map:
                matched_cap: int | None = None
                if effective_filter:
                    norm_eff = _normalize_class_key(effective_filter)
                    for d_name, rc in prev_map.items():
                        if _normalize_class_key(d_name) == norm_eff:
                            matched_cap = rc
                            break
                if matched_cap is None and len(prev_map) == 1:
                    matched_cap = next(iter(prev_map.values()))
                if matched_cap is not None:
                    effective_max_races = (
                        min(effective_max_races, matched_cap)
                        if effective_max_races is not None
                        else matched_cap
                    )
        filtered = filter_results_for_briefing(
            results,
            division_filter=effective_filter,
            boat_name=self.regatta.boat_name,
            max_races=effective_max_races,
            through_day=self.results_through_day,
            prior_races_completed_by_division=prior_map or None,
            default_prior_races=default_prior,
        )
        for w in filtered["warnings"]:
            self._add_warning(w)
        self._results_payload = filtered
        return filtered

    def get_fleet_entries(self, division_filter: str | None = None) -> dict[str, Any]:
        cache_hit = (not self.refresh) and (self.regatta_dir / "fleet_entries.json").exists()
        if self.provider.provider_name == "manual":
            mode_txt = "manual local fleet entries"
        else:
            mode_txt = "cached scratch sheet" if cache_hit else "scraping scratch sheet (headless browser)"
        with self.progress.status(f"Tool get_fleet_entries ({mode_txt})..."):
            fleet = self.provider.ensure_fleet_entries(
                self.regatta, self.regatta_dir, refresh=self.refresh
            )
        effective_filter = self.regatta.boat_class or division_filter
        self._add_source(f"Scratch Sheet / Entry List: {fleet.scratch_sheet_url}")
        filtered = filter_fleet_entries_for_briefing(
            fleet,
            division_filter=effective_filter,
            boat_name=self.regatta.boat_name,
        )
        for w in filtered["warnings"]:
            self._add_warning(w)
        return filtered

    def get_course_diagrams(self) -> dict[str, Any]:
        with self.progress.status("Tool get_course_diagrams (scanning course/diagram PDFs)..."):
            doc_result = self._load_docs()
            images_dir = self.regatta_dir / "images"
            diagrams = extract_course_diagram_images(doc_result.documents, images_dir)
            self._course_diagrams = diagrams

        for diag in diagrams:
            self._add_source(f"Course Diagram Image: {diag.title} ({diag.image_path})")
        course_docs = [
            {"title": d.title, "category": d.category, "file": d.md_path.name if d.md_path else ""}
            for d in doc_result.documents
            if any(kw in d.title.lower() for kw in ("course", "mark", "diagram", "chart", "attachment"))
        ]
        return {
            "regatta_id": self.regatta.regatta_id,
            "diagrams_count": len(diagrams),
            "diagrams": [d.model_dump() for d in diagrams],
            "course_related_documents": course_docs,
        }

    def resolve_venue_coordinates(self, venue_query: str) -> dict[str, Any]:
        if self._doc_coordinates:
            first = self._doc_coordinates[0]
            self._resolved_coords = (first.latitude, first.longitude)
            self._add_source("Coordinates extracted directly from regatta documents")
            return {
                "venue_query": venue_query,
                "latitude": first.latitude,
                "longitude": first.longitude,
                "coordinate_source": "document",
                "matched_raw_text": first.raw_text,
                "context": first.context,
                "all_document_coordinates": [c.model_dump() for c in self._doc_coordinates[:10]],
            }

        cache_path = self.regatta_dir.parent / ".geocode_cache.json"
        with self.progress.status(f"Tool resolve_venue_coordinates ('{venue_query}')..."):
            venue = geocode_venue(venue_query, cache_path=cache_path)
        if venue.coordinate_source == "geocoded" and venue.latitude is not None and venue.longitude is not None:
            self._resolved_coords = (venue.latitude, venue.longitude)
            # Keep a clean short query/city string rather than Nominatim's full street/county/ZIP display_name
            self._resolved_venue_city = venue_query.strip() or venue.city_region
            self._add_source(f"OpenStreetMap Nominatim geocode: {venue_query}")
            # Clear any earlier failed geocode warnings once coordinates are successfully resolved
            self.warnings = [
                w for w in self.warnings if not w.startswith("Could not resolve decimal coordinates for venue ")
            ]
        else:
            self._add_warning(
                f"Could not resolve decimal coordinates for venue '{venue_query}' (geocoder unavailable or no match)."
            )
        return venue.model_dump()

    def get_weather_forecast(
        self,
        latitude: float | None = None,
        longitude: float | None = None,
        target_date: str | None = None,
        timezone: str | None = None,
        first_warning_time: str | None = None,
    ) -> dict[str, Any]:
        self._weather_attempted = True
        if self.weather_provider is None or (
            self.weather_target is not None and not self.weather_target.eligible
        ):
            return {
                "available": False,
                "warnings": [
                    self._weather_unavailable_reason
                    or "No weather forecast provider eligible for this briefing."
                ],
            }

        eff_target_date = target_date or (self.weather_target.target_date if self.weather_target else None)
        eff_warning = first_warning_time or (
            self.weather_target.first_warning_time if self.weather_target else None
        )
        eff_context = self.weather_target.forecast_context if self.weather_target else ""
        eff_resolution = self.weather_target.timeline_resolution if self.weather_target else "15min"
        eff_tz = timezone or "America/New_York"

        if latitude is None or longitude is None:
            if self._resolved_coords is not None:
                latitude, longitude = self._resolved_coords
            elif self._doc_coordinates:
                latitude, longitude = (
                    self._doc_coordinates[0].latitude,
                    self._doc_coordinates[0].longitude,
                )

        if latitude is None or longitude is None or not eff_target_date:
            msg = "Cannot fetch weather forecast without resolved decimal coordinates and target race date."
            self._add_warning(msg)
            return {"available": False, "warnings": [msg]}

        res_label = "1-hour" if eff_resolution == "1h" else "15-min"
        with self.progress.status(
            f"Tool get_weather_forecast ({eff_target_date}, {res_label} @ {latitude:.4f}, {longitude:.4f})..."
        ):
            fetch_res = self.weather_provider.fetch_race_day_forecast(
                latitude=float(latitude),
                longitude=float(longitude),
                target_date=str(eff_target_date),
                timezone_name=str(eff_tz),
                first_warning_time=eff_warning,
                forecast_context=eff_context,
                resolution=eff_resolution,
                regatta_dir=self.regatta_dir,
                refresh=self.refresh,
                as_of=self.as_of,
            )

        for w in fetch_res.warnings:
            self._add_warning(w)

        if fetch_res.briefing is None:
            if fetch_res.warnings:
                self._weather_unavailable_reason = "; ".join(fetch_res.warnings)
            return {
                "available": False,
                "cache_hit": fetch_res.cache_hit,
                "api_calls_made": fetch_res.api_calls_made,
                "daily_calls_used": fetch_res.daily_calls_used,
                "daily_calls_limit": fetch_res.daily_calls_limit,
                "warnings": fetch_res.warnings,
            }

        self._weather_briefing = fetch_res.briefing
        self._add_source(
            f"OpenWeatherMap One Call API 4.0 ({res_label} timeline, {eff_target_date})"
        )
        return {
            "available": True,
            "cache_hit": fetch_res.cache_hit,
            "api_calls_made": fetch_res.api_calls_made,
            "daily_calls_used": fetch_res.daily_calls_used,
            "daily_calls_limit": fetch_res.daily_calls_limit,
            "weather_briefing": fetch_res.briefing.model_dump(),
            "warnings": fetch_res.warnings,
        }

    def get_daily_regatta_weather(
        self,
        latitude: float | None = None,
        longitude: float | None = None,
        dates: list[str] | None = None,
        timezone: str | None = None,
    ) -> dict[str, Any]:
        self._daily_weather_attempted = True
        if self.phase != "pre_regatta":
            return {
                "available": False,
                "warnings": ["Daily aggregation regatta weather is only available for pre_regatta briefings."],
            }
        if self.weather_provider is None:
            return {
                "available": False,
                "warnings": ["No weather provider configured."],
            }

        if latitude is None or longitude is None:
            if self._resolved_coords is not None:
                latitude, longitude = self._resolved_coords
            elif self._doc_coordinates:
                latitude, longitude = (
                    self._doc_coordinates[0].latitude,
                    self._doc_coordinates[0].longitude,
                )

        target_race_days: list[RaceDaySchedule] = [rd for rd in self.race_days if rd.date]
        if not target_race_days and dates:
            target_race_days = [
                RaceDaySchedule(day_number=idx, date=str(d).strip()[:10])
                for idx, d in enumerate(dates, start=1)
                if str(d).strip()
            ]
        elif not target_race_days and self.target_date:
            target_race_days = [RaceDaySchedule(day_number=1, date=self.target_date)]

        if latitude is None or longitude is None or not target_race_days:
            msg = "Cannot fetch daily regatta weather without resolved decimal coordinates and scheduled race dates."
            self._add_warning(msg)
            return {"available": False, "warnings": [msg]}

        eff_tz = timezone or "America/New_York"
        with self.progress.status(
            f"Tool get_daily_regatta_weather ({len(target_race_days)} day(s) @ {latitude:.4f}, {longitude:.4f})..."
        ):
            fetch_res = self.weather_provider.fetch_daily_regatta_weather(
                latitude=float(latitude),
                longitude=float(longitude),
                race_days=target_race_days,
                timezone_name=str(eff_tz),
                regatta_dir=self.regatta_dir,
                refresh=self.refresh,
                as_of=self.as_of,
            )

        for w in fetch_res.warnings:
            self._add_warning(w)

        if fetch_res.briefing is None:
            return {
                "available": False,
                "cache_hits": fetch_res.cache_hits,
                "api_calls_made": fetch_res.api_calls_made,
                "daily_calls_used": fetch_res.daily_calls_used,
                "daily_calls_limit": fetch_res.daily_calls_limit,
                "warnings": fetch_res.warnings,
            }

        self._daily_weather = fetch_res.briefing
        self._add_source(
            f"OpenWeatherMap One Call API 4.0 (timeline/1day daily aggregation, {len(fetch_res.briefing.days)} race day(s))"
        )
        return {
            "available": True,
            "cache_hits": fetch_res.cache_hits,
            "api_calls_made": fetch_res.api_calls_made,
            "daily_calls_used": fetch_res.daily_calls_used,
            "daily_calls_limit": fetch_res.daily_calls_limit,
            "daily_weather": fetch_res.briefing.model_dump(),
            "warnings": fetch_res.warnings,
        }

    def get_tidal_current_brief(
        self,
        lat: float | None = None,
        lon: float | None = None,
        race_date: str | None = None,
        window_start: str | None = None,
        window_end: str | None = None,
    ) -> dict[str, Any]:
        self._tides_attempted = True
        if self.phase == "pre_regatta":
            return {
                "available": False,
                "warnings": ["Tactical Tide & Current Brief is omitted on pre_regatta briefings."],
            }
        if lat is None or lon is None:
            if self._resolved_coords is not None:
                lat, lon = self._resolved_coords
            elif self._doc_coordinates:
                lat, lon = (
                    self._doc_coordinates[0].latitude,
                    self._doc_coordinates[0].longitude,
                )

        eff_date = race_date or self.tidal_target_date
        default_start, default_end = _derive_tidal_window_hhmm(eff_date, self.tidal_first_warning)
        eff_start = window_start or default_start
        eff_end = window_end or default_end

        if lat is None or lon is None:
            msg = "Cannot fetch NOAA tide/current brief without resolved decimal coordinates."
            self._add_warning(msg)
            return {"available": False, "warnings": [msg]}

        is_boat_briefing = bool((self.regatta.boat_name or "").strip())
        course_area = None
        if is_boat_briefing:
            with self.progress.status(
                f"Tool resolve_course_area ({self.regatta.boat_name} @ {float(lat):.4f}, {float(lon):.4f})..."
            ):
                try:
                    course_area = resolve_course_area(
                        float(lat),
                        float(lon),
                        regatta_dir=self.regatta_dir,
                        regatta_slug=self.regatta.slug,
                        area_name=self.regatta.name,
                        city_region=self._resolved_venue_city,
                        boat_class_focus=self.regatta.boat_class,
                        as_of=self.as_of,
                    )
                except Exception as exc:
                    self._add_warning(f"Course area resolution failed; continuing without bathymetry model: {exc}")
                    course_area = None

        with self.progress.status(
            f"Tool get_tidal_current_brief ({eff_date or 'today'} @ {float(lat):.4f}, {float(lon):.4f})..."
        ):
            try:
                if is_boat_briefing:
                    raw_payload = self.tide_fetcher(
                        float(lat),
                        float(lon),
                        eff_date,
                        eff_start,
                        eff_end,
                        as_of=self.as_of,
                        course_area=course_area,
                        images_dir=self.regatta_dir / "images",
                        enable_bathymetry_model=True,
                    )
                else:
                    raw_payload = self.tide_fetcher(
                        float(lat),
                        float(lon),
                        eff_date,
                        eff_start,
                        eff_end,
                        as_of=self.as_of,
                    )
            except TypeError:
                try:
                    raw_payload = self.tide_fetcher(
                        float(lat),
                        float(lon),
                        eff_date,
                        eff_start,
                        eff_end,
                        as_of=self.as_of,
                    )
                except TypeError:
                    # Support custom callables matching the 5-argument signature without as_of
                    raw_payload = self.tide_fetcher(
                        float(lat),
                        float(lon),
                        eff_date,
                        eff_start,
                        eff_end,
                    )
            except Exception as exc:
                msg = f"NOAA tide/current retrieval failed: {exc}"
                self._add_warning(msg)
                return {"available": False, "warnings": [msg]}

        try:
            tidal = TidalCurrentBriefing.model_validate(raw_payload)
        except Exception as exc:
            msg = f"Invalid NOAA tide/current payload returned: {exc}"
            self._add_warning(msg)
            return {"available": False, "warnings": [msg]}

        for w in tidal.warnings:
            self._add_warning(w)

        has_data = bool(tidal.tide_events or tidal.current_stations or tidal.live_nowcast)
        if has_data:
            self._tidal_current_briefing = tidal
            st_labels: list[str] = []
            if tidal.tide_station:
                st_labels.append(f"Tide {tidal.tide_station.station_id} ({tidal.tide_station.name})")
            for cs in tidal.current_stations:
                st_labels.append(f"Current {cs.station.station_id} ({cs.station.station_type or '?'})")
            if tidal.live_nowcast:
                st_labels.append(f"PORTS {tidal.live_nowcast.station.station_id}")
            self._add_source(f"NOAA CO-OPS Tides & Currents ({tidal.race_date}): " + ", ".join(st_labels))
            if tidal.modeled_currents is not None:
                mc = tidal.modeled_currents
                self._add_source(
                    f"Bathymetry 2D Current Model ({mc.dem_source}, {mc.regime}, "
                    f"{len(mc.spot_currents)} spots, unvalidated estimate)"
                )

        return raw_payload

    def get_competitor_feedback(self) -> dict[str, Any]:
        self._feedback_attempted = True
        if not self.allow_results or not (self.regatta.boat_name or "").strip():
            return {
                "available": False,
                "feedback_excluded": True,
                "reason": (
                    "Competitor feedback is strictly per-boat and excluded from generic regatta briefings."
                    if not (self.regatta.boat_name or "").strip()
                    else "No competitor feedback is permitted before Day 1 racing completes."
                ),
                "days_covered": [],
                "feedback_count": 0,
                "source_files": [],
                "entries": [],
                "warnings": [],
            }
        with self.progress.status("Tool get_competitor_feedback (scanning feedback/ notes)..."):
            payload = load_feedback_for_briefing(
                regatta_dir=self.regatta_dir,
                phase=self.phase,
                day_number=self.day_number,
                target_date=self.target_date,
                boat_class=self.regatta.boat_class,
                boat_name=self.regatta.boat_name,
            )
        for w in payload.get("warnings", []):
            self._add_warning(w)
        if payload.get("available"):
            self._feedback_payload = payload
            for entry in payload.get("entries", []):
                day_tag = f"Day {entry['day_number']}" if entry.get("day_number") is not None else (entry.get("race_date") or "Debrief")
                self._add_source(f"Competitor Feedback ({day_tag}): {entry['filename']}")
        return payload

    def get_boat_tuning_setup(self) -> dict[str, Any]:
        self._boat_setup_attempted = True
        if self.boat_config is None or self.boat_config.tuning_guide is None:
            return {
                "available": False,
                "reason": "No boat configuration with a tuning guide is linked for this regatta.",
                "warnings": [],
            }

        tg_cfg = self.boat_config.tuning_guide
        pdf_path = resolve_tuning_guide_pdf_path(
            self.boat_config,
            config_path=self.boat_config_path,
        )
        if pdf_path is None:
            msg = (
                f"Tuning guide PDF '{tg_cfg.pdf_path}' configured for boat "
                f"'{self.boat_config.boat_name}' ({self.boat_config.boat_class}) was not found."
            )
            self._add_warning(msg)
            return {"available": False, "warnings": [msg]}

        cache_dir = tuning_cache_dir(self.boats_dir)
        with self.progress.status(
            f"Tool get_boat_tuning_setup ({self.boat_config.boat_name} · {pdf_path.name})..."
        ):
            try:
                profile, _, _, cache_hit, ext_warnings = extract_tuning_guide_profile(
                    pdf_path,
                    cache_dir,
                    boat_class_hint=self.boat_config.boat_class,
                    sailmaker_hint=tg_cfg.sailmaker,
                    client=self.tuning_client,
                    model=self.tuning_model,
                    refresh=False,
                )
            except Exception as exc:
                msg = f"Failed to load/extract tuning guide '{pdf_path.name}' for '{self.boat_config.boat_name}': {exc}"
                self._add_warning(msg)
                return {"available": False, "warnings": [msg]}

            for w in ext_warnings:
                self._add_warning(w)

            setup = match_tuning_guide_to_forecast(
                self.boat_config,
                profile,
                weather_briefing=self._weather_briefing,
                weather_unavailable_reason=self._weather_unavailable_reason or None,
            )

        self._boat_setup_briefing = setup
        self._boat_setup_matched_with_weather = bool(
            self._weather_briefing is not None and self._weather_briefing.timeline
        )
        self._add_source(
            f"Boat Tuning Guide ({self.boat_config.boat_name}): {profile.title} ({pdf_path.name})"
        )
        return {
            "available": True,
            "cache_hit": cache_hit,
            "forecast_matched": setup.forecast_matched,
            "boat_setup": setup.model_dump(),
            "warnings": ext_warnings,
        }

    def get_pre_race_plan(self) -> dict[str, Any]:
        self._pre_race_plan_attempted = True
        if self.phase != "end_of_day" or not (self.regatta.boat_name or "").strip():
            return {
                "available": False,
                "source_pre_day_file": "",
                "strategic_considerations": None,
                "has_process_goals": False,
                "weather_headline": "",
                "weather_wind_summary": "",
            }
        with self.progress.status("Tool get_pre_race_plan (loading Day N morning written race plan)..."):
            payload = _load_same_day_pre_race_plan(
                regatta_dir=self.regatta_dir,
                day_number=self.day_number,
                target_date=self.target_date,
                boat_name=self.regatta.boat_name,
            )
        self._pre_race_plan_payload = payload
        if payload.get("available") and payload.get("source_pre_day_file"):
            self._add_source(f"Morning Written Race Plan: {payload['source_pre_day_file']}")
        return payload

    def get_race_telemetry(self) -> dict[str, Any]:
        self._telemetry_attempted = True
        if self.phase != "end_of_day" or not (self.regatta.boat_name or "").strip():
            return {"available": False, "reason": "Race telemetry is only loaded on boat-specific end_of_day briefings."}

        prior_by_div, default_prior = _lookup_prior_races_completed(
            self.regatta_dir,
            self.day_number,
            boat_name=self.regatta.boat_name,
        )
        prior_races = default_prior
        if self.regatta.boat_class and prior_by_div:
            norm_cls = _normalize_class_key(self.regatta.boat_class)
            for div_name, rc in prior_by_div.items():
                if _normalize_class_key(div_name) == norm_cls:
                    prior_races = rc
                    break

        with self.progress.status("Tool get_race_telemetry (analyzing Vakaros GPS/IMU CSV)..."):
            tb, track_bundles, warns = load_race_telemetry_for_briefing(
                self.regatta_dir,
                self.phase,
                boat_name=self.regatta.boat_name,
                target_date=self.target_date,
                timezone_name="America/New_York",
                first_warning_time=self.race_day_first_warning,
                prior_races_completed=prior_races,
                explicit_file=self.telemetry_file,
            )

        for w in warns:
            self._add_warning(w)

        if tb is None:
            return {"available": False, "warnings": warns}

        # Deterministically render per-race GPS track PNG maps
        for track, slices in track_bundles:
            for s_idx, e_idx, race_obj in slices:
                try:
                    race_obj.track_map = render_race_track_map(
                        track,
                        s_idx,
                        e_idx,
                        race_obj,
                        regatta_dir=self.regatta_dir,
                        boat_name=self.regatta.boat_name or tb.boat_name,
                    )
                except Exception as exc:
                    self._add_warning(f"Failed to render GPS track map for {race_obj.race_label}: {exc}")

        self._race_telemetry_briefing = tb
        for sf in tb.source_files:
            self._add_source(f"Vakaros Atlas Telemetry ({tb.boat_name}): {sf}")
        if tb.sidecar_used and tb.sidecar_file:
            self._add_source(f"Telemetry Sidecar Overrides: {tb.sidecar_file}")

        return build_llm_telemetry_payload(tb)

    def _summarize_tool_result(self, name: str, output: dict[str, Any], duration_s: float) -> str:
        if name == "get_regatta_overview":
            doc_count = len(output.get("available_documents", []))
            return f"overview ready ({doc_count} document(s), {duration_s:.1f}s)"
        if name == "get_event_documents":
            docs = output.get("documents", [])
            total_kb = sum(len(d.get("content", "")) for d in docs) / 1024.0
            coord_n = len(output.get("extracted_coordinates", []))
            return f"loaded {len(docs)} doc(s) ({total_kb:.1f} KB, {coord_n} doc coord(s), {duration_s:.1f}s)"
        if name == "get_race_results":
            div_count = output.get("divisions_returned", 0)
            total_div = output.get("total_divisions", div_count)
            return f"loaded {div_count}/{total_div} division(s) ({duration_s:.1f}s)"
        if name == "get_fleet_entries":
            divs = output.get("divisions", [])
            boats = sum(d.get("boats_count", 0) for d in divs)
            return f"loaded {boats} entered boat(s) in {len(divs)} division(s) ({duration_s:.1f}s)"
        if name == "get_course_diagrams":
            diag_n = output.get("diagrams_count", 0)
            return f"rendered {diag_n} course diagram image(s) ({duration_s:.1f}s)"
        if name == "resolve_venue_coordinates":
            lat, lon = output.get("latitude"), output.get("longitude")
            src = output.get("coordinate_source", "unresolved")
            if lat is not None and lon is not None:
                return f"{lat:.5f}, {lon:.5f} ({src}, {duration_s:.1f}s)"
            return f"unresolved ({duration_s:.1f}s)"
        if name == "get_weather_forecast":
            if not output.get("available"):
                return f"unavailable ({output.get('api_calls_made', 0)} call(s), {duration_s:.1f}s)"
            wb = output.get("weather_briefing") or {}
            steps_n = len(wb.get("timeline") or [])
            alerts_n = len(wb.get("alerts") or [])
            step_lbl = "1-hr" if wb.get("timeline_resolution") == "1h" else "15-min"
            calls = output.get("api_calls_made", 0)
            used = output.get("daily_calls_used")
            limit = output.get("daily_calls_limit")
            quota_str = f", daily {used}/{limit}" if used is not None and limit is not None else ""
            cache_str = "cached, " if output.get("cache_hit") else ""
            return (
                f"{steps_n} {step_lbl} step(s), {alerts_n} alert(s) "
                f"({cache_str}{calls} call(s){quota_str}, {duration_s:.1f}s)"
            )
        if name == "get_daily_regatta_weather":
            if not output.get("available"):
                return f"unavailable ({output.get('api_calls_made', 0)} call(s), {duration_s:.1f}s)"
            dw = output.get("daily_weather") or {}
            days_n = len(dw.get("days") or [])
            calls = output.get("api_calls_made", 0)
            hits = output.get("cache_hits", 0)
            used = output.get("daily_calls_used")
            limit = output.get("daily_calls_limit")
            quota_str = f", daily {used}/{limit}" if used is not None and limit is not None else ""
            cache_str = f"{hits} cached, " if hits else ""
            return f"{days_n} race day(s) ({cache_str}{calls} call(s){quota_str}, {duration_s:.1f}s)"
        if name == "get_tidal_current_brief":
            if output.get("available") is False:
                return f"unavailable ({duration_s:.1f}s)"
            tides_n = len(output.get("tide_events") or [])
            curr_sts = output.get("current_stations") or []
            live_str = ", live PORTS" if output.get("live_nowcast") else ""
            return f"{tides_n} tide event(s), {len(curr_sts)} current station(s){live_str} ({duration_s:.1f}s)"
        if name == "get_competitor_feedback":
            cnt = output.get("feedback_count", 0)
            if not cnt:
                return f"no matching feedback files ({duration_s:.1f}s)"
            days = output.get("days_covered") or []
            day_str = ", ".join(f"Day {d}" for d in days) if days else "matched"
            return f"loaded {cnt} feedback file(s) ({day_str}, {duration_s:.1f}s)"
        if name == "get_boat_tuning_setup":
            if not output.get("available"):
                return f"unavailable ({duration_s:.1f}s)"
            bs = output.get("boat_setup") or {}
            cache_lbl = "cached" if output.get("cache_hit") else "extracted"
            if bs.get("forecast_matched"):
                pb = (bs.get("primary_band") or {}).get("band_name") or "matched"
                pat_n = len(bs.get("matched_patterns") or [])
                return f"{bs.get('boat_name', 'boat')} -> {pb} band, {pat_n} pattern(s) ({cache_lbl}, {duration_s:.1f}s)"
            ref_n = len(bs.get("reference_bands") or [])
            return f"{bs.get('boat_name', 'boat')} -> base reference ({ref_n} band(s), {cache_lbl}, {duration_s:.1f}s)"
        if name == "get_pre_race_plan":
            if not output.get("available"):
                return f"no same-day pre_day plan found ({duration_s:.1f}s)"
            sc = output.get("strategic_considerations") or {}
            goals_n = len(sc.get("process_goals") or [])
            src_f = output.get("source_pre_day_file") or "pre_day.json"
            return f"loaded {src_f} ({goals_n} process goal(s), {duration_s:.1f}s)"
        if name == "get_race_telemetry":
            if not output.get("available"):
                return f"no matching boat telemetry CSV ({duration_s:.1f}s)"
            races_n = len(output.get("races") or [])
            dist_nm = output.get("racing_distance_nm", 0.0)
            max_sog = output.get("overall_max_sog_kts", 0.0)
            return f"analyzed {races_n} race(s), {dist_nm} nm, peak {max_sog} kt ({duration_s:.1f}s)"
        return f"done ({duration_s:.1f}s)"

    def dispatch(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        safe_args = args or {}
        t0 = time.monotonic()
        if name == "get_regatta_overview":
            output = self.get_regatta_overview()
        elif name == "get_event_documents":
            output = self.get_event_documents(categories=safe_args.get("categories"))
        elif name == "get_race_results":
            output = self.get_race_results(division_filter=safe_args.get("division_filter"))
        elif name == "get_fleet_entries":
            output = self.get_fleet_entries(division_filter=safe_args.get("division_filter"))
        elif name == "get_course_diagrams":
            output = self.get_course_diagrams()
        elif name == "resolve_venue_coordinates":
            output = self.resolve_venue_coordinates(venue_query=str(safe_args.get("venue_query", "")))
        elif name == "get_weather_forecast":
            output = self.get_weather_forecast(
                latitude=safe_args.get("latitude"),
                longitude=safe_args.get("longitude"),
                target_date=safe_args.get("target_date"),
                timezone=safe_args.get("timezone"),
                first_warning_time=safe_args.get("first_warning_time"),
            )
        elif name == "get_daily_regatta_weather":
            output = self.get_daily_regatta_weather(
                latitude=safe_args.get("latitude"),
                longitude=safe_args.get("longitude"),
                dates=safe_args.get("dates"),
                timezone=safe_args.get("timezone"),
            )
        elif name == "get_tidal_current_brief":
            output = self.get_tidal_current_brief(
                lat=safe_args.get("lat"),
                lon=safe_args.get("lon"),
                race_date=safe_args.get("race_date"),
                window_start=safe_args.get("window_start"),
                window_end=safe_args.get("window_end"),
            )
        elif name == "get_competitor_feedback":
            output = self.get_competitor_feedback()
        elif name == "get_boat_tuning_setup":
            output = self.get_boat_tuning_setup()
        elif name == "get_pre_race_plan":
            output = self.get_pre_race_plan()
        elif name == "get_race_telemetry":
            output = self.get_race_telemetry()
        else:
            output = {"error": f"Unknown tool '{name}'"}

        dt = time.monotonic() - t0
        self.progress.record_timing("tools", dt)
        summary = self._summarize_tool_result(name, output, dt)
        self.progress.info(f"[bold]Tool[/bold] `{name}` -> {summary}")
        if safe_args:
            self.progress.detail(f"args={json.dumps(safe_args)}")
        self.tool_calls_log.append({"tool": name, "args": safe_args, "seconds": round(dt, 2)})
        return output


class MorningBriefingAgent:
    """Gemini API agent combining Function Calling (Stage 1) and Structured Outputs (Stage 2)."""

    def __init__(
        self,
        model: str | None = None,
        client: genai.Client | None = None,
        dotenv_path: Path | None = None,
        weather_provider: WeatherProvider | None = None,
        tide_fetcher: Callable[..., dict[str, Any]] | None = None,
        boats_dir: Path | None = None,
    ) -> None:
        self.model = model or os.environ.get("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
        self._custom_weather_provider = weather_provider is not None
        self.weather_provider = weather_provider or get_weather_provider("openweathermap")
        self._custom_tide_fetcher = tide_fetcher is not None
        self.tide_fetcher = tide_fetcher or fetch_noaa_tidal_current_brief
        self.boats_dir = boats_dir or DEFAULT_BOATS_DIR
        if client is not None:
            self.client = client
        else:
            api_key = get_gemini_api_key(dotenv_path=dotenv_path)
            # Fail fast on transient 503s so fallback happens in ~1-2s instead of ~30s of silent backoff
            http_options = types.HttpOptions(
                retry_options=types.HttpRetryOptions(
                    attempts=HTTP_RETRY_ATTEMPTS,
                    initial_delay=0.5,
                    max_delay=2.0,
                )
            )
            self.client = genai.Client(api_key=api_key, http_options=http_options)

    @staticmethod
    def _is_transient_error(exc: Exception) -> bool:
        msg = str(exc)
        return any(
            token in msg for token in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "404", "NOT_FOUND")
        )

    def _model_candidates(self) -> list[str]:
        return [self.model] + [m for m in FALLBACK_GEMINI_MODELS if m != self.model]

    def _call_model(
        self,
        *,
        contents: Any,
        config: types.GenerateContentConfig,
        progress: ProgressReporter,
        label: str,
        timing_bucket: str,
    ) -> Any:
        """Call Gemini generate_content with live status and fast failover on transient errors."""
        candidates = self._model_candidates()
        last_exc: Exception | None = None
        for idx, model_name in enumerate(candidates):
            t0 = time.monotonic()
            try:
                with progress.status(f"{label} ({model_name})..."):
                    response = self.client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=config,
                    )
                dt = time.monotonic() - t0
                progress.record_timing(timing_bucket, dt)
                if model_name != self.model:
                    self.model = model_name
                progress.detail(f"{label} finished via {model_name} in {dt:.1f}s")
                return response
            except Exception as exc:
                dt = time.monotonic() - t0
                progress.record_timing(timing_bucket, dt)
                if self._is_transient_error(exc) and idx < len(candidates) - 1:
                    next_model = candidates[idx + 1]
                    progress.warn(
                        f"Model '{model_name}' unavailable after {dt:.1f}s; switching to '{next_model}'."
                    )
                    last_exc = exc
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("No Gemini model candidates available.")

    def _call_model_stream(
        self,
        *,
        contents: Any,
        config: types.GenerateContentConfig,
        progress: ProgressReporter,
        label: str,
        timing_bucket: str,
    ) -> Any:
        """Stream structured JSON from Gemini so the user sees live bytes arriving."""
        if not hasattr(self.client.models, "generate_content_stream"):
            return self._call_model(
                contents=contents,
                config=config,
                progress=progress,
                label=label,
                timing_bucket=timing_bucket,
            )

        candidates = self._model_candidates()
        last_exc: Exception | None = None
        for idx, model_name in enumerate(candidates):
            t0 = time.monotonic()
            chunks: list[str] = []
            received_bytes = 0
            last_logged_kb = 0
            try:
                with progress.status(f"{label} ({model_name})...") as handle:
                    stream = self.client.models.generate_content_stream(
                        model=model_name,
                        contents=contents,
                        config=config,
                    )
                    for chunk in stream:
                        chunk_text = getattr(chunk, "text", None) or ""
                        if chunk_text:
                            chunks.append(chunk_text)
                            received_bytes += len(chunk_text.encode("utf-8"))
                            kb = received_bytes / 1024.0
                            should_log = (int(kb) >= last_logged_kb + 2)
                            if should_log:
                                last_logged_kb = int(kb)
                            progress.update_status(
                                handle,
                                f"{label} ({model_name}) — {kb:.1f} KB received...",
                                log_non_tty=should_log,
                            )
                dt = time.monotonic() - t0
                progress.record_timing(timing_bucket, dt)
                if model_name != self.model:
                    self.model = model_name
                progress.info(
                    f"{label} complete ({received_bytes / 1024.0:.1f} KB via `{model_name}`, {dt:.1f}s)"
                )
                return SimpleNamespace(parsed=None, text="".join(chunks))
            except Exception as exc:
                dt = time.monotonic() - t0
                progress.record_timing(timing_bucket, dt)
                if (not chunks) and self._is_transient_error(exc) and idx < len(candidates) - 1:
                    next_model = candidates[idx + 1]
                    progress.warn(
                        f"Model '{model_name}' unavailable after {dt:.1f}s; switching to '{next_model}'."
                    )
                    last_exc = exc
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("No Gemini model candidates available.")

    def extract_schedule(
        self,
        regatta: RegattaInput,
        provider: RegattaProvider,
        regatta_dir: Path,
        refresh: bool = False,
        progress: ProgressReporter | None = None,
    ) -> RegattaScheduleExtraction:
        """Extract all scheduled race dates for a multi-day/series regatta using Structured Outputs."""
        prog = progress or ProgressReporter(quiet=True)
        cache_path = regatta_dir / "schedule.json"
        cached_schedule: RegattaScheduleExtraction | None = None
        if cache_path.exists():
            try:
                parsed_cache = RegattaScheduleExtraction.model_validate(
                    json.loads(cache_path.read_text(encoding="utf-8"))
                )
                if parsed_cache.race_days:
                    cached_schedule = parsed_cache
            except Exception:
                pass
        if not refresh and cached_schedule is not None:
            prog.info(
                f"Loaded cached racing schedule ({len(cached_schedule.race_days)} race day(s)) from `schedule.json`."
            )
            return cached_schedule

        ctx = BriefingToolContext(regatta, provider, regatta_dir, refresh=refresh, progress=prog)
        overview = ctx.get_regatta_overview()
        docs = ctx.get_event_documents()

        prompt = (
            "Extract the complete racing schedule for this regatta from the official documents below.\n"
            "IMPORTANT: If the NOR/SIs describe a recurring series (e.g., 'all races on Sundays from "
            "November 15 - December 20, 2026, six days of racing'), expand EVERY individual race date "
            "into separate RaceDaySchedule items in chronological order (day_number 1..N, exact YYYY-MM-DD dates, "
            "day_of_week, first_warning_time, scheduled_races).\n"
            "Focus on the specific regatta/series matching the regatta_name and regatta_id.\n\n"
            f"Regatta Input: {regatta.model_dump_json()}\n"
            f"Overview: {json.dumps(overview)}\n"
            f"Documents: {json.dumps(docs)}"
        )

        response = self._call_model(
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=(
                    "You are a precise sailing regatta logistics extractor. "
                    "Extract exact ISO dates (YYYY-MM-DD) and local warning times strictly from the provided NOR/SI documents."
                ),
                response_mime_type="application/json",
                response_schema=RegattaScheduleExtraction,
                temperature=0.0,
            ),
            progress=prog,
            label="Extracting multi-day schedule",
            timing_bucket="schedule_llm",
        )

        schedule = self._parse_structured_response(response, RegattaScheduleExtraction)
        if schedule.race_days:
            regatta_dir.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(schedule.model_dump_json(indent=2), encoding="utf-8")
            return schedule
        if cached_schedule is not None:
            prog.warn(
                "Refreshed schedule extraction returned 0 race days; keeping existing cached `schedule.json`."
            )
            return cached_schedule
        return schedule

    def generate_briefing(
        self,
        regatta: RegattaInput,
        provider: RegattaProvider,
        regatta_dir: Path,
        request: BriefingRequest,
        refresh: bool = False,
        max_tool_rounds: int = MAX_TOOL_ROUNDS,
        progress: ProgressReporter | None = None,
        race_days: list[RaceDaySchedule] | None = None,
        as_of: datetime | None = None,
        telemetry_file: Path | None = None,
    ) -> RegattaBriefing:
        """Run Stage 1 (Function Calling loop) and Stage 2 (Streaming Structured Outputs synthesis)."""
        prog = progress or ProgressReporter(quiet=True)
        cutoff_day = results_cutoff_day(request)
        allow_results = (cutoff_day is None) or (cutoff_day >= 1)
        max_races_cap = (
            max_completed_races_through_day(race_days or [], cutoff_day) if allow_results else 0
        )
        now_dt = as_of or datetime.now().astimezone()
        weather_target = resolve_weather_target(
            request=request,
            race_days=race_days or [],
            as_of=now_dt,
        )
        tidal_target_date, tidal_first_warning = _resolve_tidal_target(
            request=request,
            race_days=race_days or [],
        )
        tidal_win_start, tidal_win_end = _derive_tidal_window_hhmm(
            tidal_target_date,
            tidal_first_warning,
        )

        # Resolve target day's first warning time for telemetry start anchoring on end_of_day
        race_day_first_warning: str | None = None
        for rd in (race_days or []):
            if (request.day_number is not None and rd.day_number == request.day_number) or (
                request.target_date and rd.date == request.target_date
            ):
                race_day_first_warning = rd.first_warning_time
                break

        # Link boat configuration ONLY when boat_name is defined in regattas.csv (or CLI) on pre-race phases
        boat_config: BoatConfig | None = None
        boat_config_path: Path | None = None
        boat_resolve_warnings: list[str] = []
        if request.phase in ("pre_day", "pre_regatta") and regatta.boat_name:
            boat_config, boat_config_path, boat_resolve_warnings = resolve_boat_config(
                regatta.boat_name,
                regatta.boat_class,
                boats_dir=self.boats_dir,
            )
        has_boat_tuning = bool(boat_config is not None and boat_config.tuning_guide is not None)

        ctx = BriefingToolContext(
            regatta,
            provider,
            regatta_dir,
            refresh=refresh,
            progress=prog,
            allow_results=allow_results,
            results_through_day=cutoff_day if allow_results else 0,
            max_races_cap=max_races_cap if allow_results else 0,
            weather_provider=self.weather_provider if (weather_target.eligible or request.phase == "pre_regatta") else None,
            weather_target=weather_target,
            race_days=race_days,
            tide_fetcher=self.tide_fetcher,
            tidal_target_date=tidal_target_date,
            tidal_first_warning=tidal_first_warning,
            as_of=now_dt,
            phase=request.phase,
            day_number=request.day_number,
            target_date=request.target_date,
            boats_dir=self.boats_dir,
            boat_config=boat_config,
            boat_config_path=boat_config_path,
            tuning_client=self.client,
            tuning_model=self.model,
            telemetry_file=telemetry_file,
            race_day_first_warning=race_day_first_warning,
        )
        for bw in boat_resolve_warnings:
            ctx._add_warning(bw)
        if not weather_target.eligible and weather_target.skip_reason:
            if request.phase == "pre_day":
                ctx._add_warning(weather_target.skip_reason)
            else:
                prog.detail(weather_target.skip_reason)

        has_boat_focus = bool((regatta.boat_name or "").strip())
        tool_spec = _build_tool_declarations(
            include_results=allow_results,
            include_fleet_entries=(request.phase == "pre_regatta" or (request.phase == "pre_day" and not allow_results)),
            include_weather=weather_target.eligible,
            include_daily_weather=(request.phase == "pre_regatta"),
            include_tides=bool(tidal_target_date),
            include_course_diagrams=(request.phase != "end_of_day"),
            include_feedback=(allow_results and has_boat_focus),
            include_boat_tuning=has_boat_tuning,
            include_pre_race_plan=(request.phase == "end_of_day" and has_boat_focus),
            include_telemetry=(request.phase == "end_of_day" and has_boat_focus),
        )
        now_iso = now_dt.isoformat()

        weather_stage1_directive = ""
        if weather_target.eligible:
            weather_stage1_directive = (
                f"\n\nWEATHER BRIEFING REQUIREMENT ({weather_target.forecast_context}):\n"
                f"- After calling resolve_venue_coordinates, call get_weather_forecast with the resolved decimal "
                f"latitude/longitude, target_date=\"{weather_target.target_date}\", the venue IANA timezone, "
                f"and first_warning_time=\"{weather_target.first_warning_time or ''}\".\n"
                "- Note wind speed/gust trends in knots, wind direction shifts (right/left trend), temperature, "
                "visibility, general conditions, and any active official weather alerts."
            )
        if request.phase == "pre_regatta":
            weather_stage1_directive += (
                "\n\nDAILY AGGREGATION REGATTA WEATHER REQUIREMENT (PRE-REGATTA ONLY):\n"
                "- After calling resolve_venue_coordinates, call get_daily_regatta_weather with the resolved decimal "
                "latitude/longitude to retrieve OpenWeatherMap One Call API 4.0 daily aggregation data (timeline/1day: "
                "temperature min/max/day, precipitation volume/probability, and wind speed/direction/gusts) for every "
                "scheduled day of the regatta.\n"
                "- Note expected wind speed/direction in knots, daily low/high temperatures (°F), and precipitation "
                "amounts so racers can prepare sails, rig setup, and clothing/foul-weather gear."
            )

        tidal_stage1_directive = ""
        if tidal_target_date:
            tidal_stage1_directive = (
                f"\n\nNOAA TIDE & CURRENT REQUIREMENT (Race Date: {tidal_target_date}, Window: {tidal_win_start}–{tidal_win_end}):\n"
                f"- After calling resolve_venue_coordinates, call get_tidal_current_brief with the resolved decimal "
                f"lat/lon, race_date=\"{tidal_target_date}\", window_start=\"{tidal_win_start}\", "
                f"and window_end=\"{tidal_win_end}\" (adjusting the window if the SIs specify different racing hours).\n"
                "- Cross-reference tidal turns, slack-water windows, flood/ebb velocities (knots & deg T), live PORTS "
                "nowcast observations (if available), forecast wind direction, and SI course/mark geometry."
            )

        if not allow_results:
            results_policy_directive = (
                "\n\nSTRICT PRE-RACE RESULTS RULE:\n"
                "- NO races have been completed yet for this briefing. Do NOT include any race results, "
                "standings, scores, or statements claiming races were completed.\n"
                "- Set results_recap to an empty list ([]).\n"
                "- Describe all scheduled race days in future/planned tense."
            )
        elif cutoff_day is not None:
            day_span = "Day 1" if cutoff_day == 1 else f"Days 1 through {cutoff_day}"
            results_policy_directive = (
                f"\n\nSTRICT CAUSAL RESULTS RULE:\n"
                f"- Include cumulative race results ONLY from already-completed racing: {day_span}.\n"
                f"- Do NOT reference, include, or speculate about any races after Day {cutoff_day}."
            )
        else:
            results_policy_directive = ""

        class_focus_directive = ""
        if regatta.boat_class:
            results_line = (
                f"- When calling get_race_results, pass division_filter=\"{regatta.boat_class}\".\n"
                f"- Restrict results_recap strictly to the {regatta.boat_class} division (do not include unrelated classes).\n"
                if allow_results
                else "- Do NOT include any race results (leave results_recap empty []).\n"
            )
            class_focus_directive = (
                f"\n\nCLASS FOCUS REQUIREMENT — DESIGNATED BOAT CLASS: {regatta.boat_class}\n"
                f"- Tailor this entire briefing specifically for a crew racing in the {regatta.boat_class} class.\n"
                f"- Prominently feature all {regatta.boat_class}-specific rules, class rule modifications, amendments, "
                f"start order/fleet flags, scoring rules, and logistics.\n"
                f"- OMIT rules and requirements that apply exclusively to other classes (e.g., do not clutter safety or "
                f"scoring sections with ORC/PHRF-only certificates or SER categories unless they explicitly apply to {regatta.boat_class}).\n"
                + results_line
                + f"- Include `{regatta.boat_class}` in the briefing headline."
            )

        feedback_stage1_directive = ""
        if allow_results and has_boat_focus:
            if request.phase == "end_of_day":
                feedback_stage1_directive = (
                    "\n\nCOMPETITOR FEEDBACK REQUIREMENT (POST-RACE DEBRIEF):\n"
                    "- Always call get_competitor_feedback to load any competitor on-water debrief notes for THIS race day.\n"
                    "- Cross-reference observed wind/shifts/puffs, current behavior, start bias, upwind/downwind lanes, "
                    "and traffic notes against the official race results."
                )
            elif request.phase == "pre_day":
                feedback_stage1_directive = (
                    "\n\nCOMPETITOR FEEDBACK REQUIREMENT (ALL PREVIOUS RACE DAYS):\n"
                    "- Always call get_competitor_feedback to load competitor debrief notes from ALL previous completed race days "
                    "(Days 1..N-1).\n"
                    "- Identify recurring venue patterns (wind shifts, seawall/shoreline current relief, favored lanes, traffic "
                    "bottlenecks) and crew takeaways to inform today's pre-race briefing."
                )

        boat_tuning_stage1_directive = ""
        if has_boat_tuning and boat_config is not None:
            order_hint = (
                "AFTER calling get_weather_forecast so the tuning guide is matched against the live race-window wind forecast"
                if weather_target.eligible
                else "to load the boat's base rig setup, sail selection ranges, and quick-tune reference bands"
            )
            boat_tuning_stage1_directive = (
                f"\n\nBOAT CONFIGURATION & TUNING GUIDE REQUIREMENT (Boat: {boat_config.boat_name}, Class: {boat_config.boat_class}):\n"
                f"- Call get_boat_tuning_setup {order_hint}.\n"
                "- Review the matched primary/transition wind bands, Loos gauge/shroud settings, wind-strength sail/batten "
                "selection (remembering the boat carries both light/AP and heavy air sails/battens and picks by wind strength), "
                "and every matched wind-pattern rule (building/dying breeze, gusts/puffs, shifts, thresholds, sea state)."
            )

        pre_race_plan_stage1_directive = ""
        if request.phase == "end_of_day" and has_boat_focus:
            pre_race_plan_stage1_directive = (
                "\n\nMORNING WRITTEN RACE PLAN REQUIREMENT (POST-RACE EXECUTION REVIEW):\n"
                "- Always call get_pre_race_plan to load Day N's saved morning written race plan and process goals.\n"
                "- Compare the morning Start/Beat/Run calls and process goals strictly against get_competitor_feedback "
                "and get_race_results without fabricating on-water observations."
            )

        stage1_system = (
            "You are an expert sailing coach and regatta race logistics coordinator. "
            "Your job is to gather all grounded facts for a racer's regatta briefing by calling the provided tools.\n"
            "Rules:\n"
            "1. Never guess dates, times, VHF channels, coordinates, rules, or race results—always call the tools.\n"
            "2. Always call get_regatta_overview and get_event_documents.\n"
            "3. Always call resolve_venue_coordinates using the venue/club and city/state found in the documents "
            "so the final briefing includes normalized signed decimal latitude and longitude.\n"
            "4. Only call get_race_results and get_competitor_feedback when they are available in your tool list "
            "(Day 2+ pre_day and end_of_day).\n"
            "5. If the regatta is a multi-day event or weekly series (e.g., Sundays Nov 15 - Dec 20), list every "
            "individual scheduled race date clearly.\n"
            "6. Distinguish NOR vs. SI vs. Amendments (note that Sailing Instructions and Amendments supersede NOR).\n\n"
            + _PHASE_GUIDANCE[request.phase]
            + weather_stage1_directive
            + tidal_stage1_directive
            + boat_tuning_stage1_directive
            + feedback_stage1_directive
            + pre_race_plan_stage1_directive
            + results_policy_directive
            + class_focus_directive
        )

        user_prompt = (
            f"Prepare grounded research notes for a `{request.phase}` regatta briefing.\n"
            f"- Regatta ID: {regatta.regatta_id}\n"
            f"- Regatta Name: {regatta.name}\n"
            f"- Provider: {provider.provider_name}\n"
            f"- Event URL: {provider.event_url(regatta)}\n"
            f"- Current Local Timestamp: {now_iso}\n"
            f"- Target Race Date: {request.target_date or 'N/A (entire regatta)'}\n"
            f"- Race Day Number: {request.day_number or 'N/A'} of {request.total_race_days or 'unknown'}\n"
            f"- Scheduling Context: {request.reason}\n"
            f"- Optional Boat Class Focus: {regatta.boat_class or 'All divisions'}\n"
            f"- Optional Boat Name Focus: {regatta.boat_name or 'None'}\n\n"
            "Use the available tools to gather all required documents, venue coordinates, and (when relevant) "
            "race results, then write a thorough, factual research summary."
        )

        contents: list[Any] = [
            types.Content(role="user", parts=[types.Part.from_text(text=user_prompt)])
        ]

        tool_results_transcript: list[dict[str, Any]] = []
        research_notes = ""

        for turn in range(1, max_tool_rounds + 1):
            response = self._call_model(
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=stage1_system,
                    tools=[tool_spec],
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                    temperature=0.1,
                ),
                progress=prog,
                label=f"Stage 1 · Turn {turn}: researching regatta",
                timing_bucket="stage1_llm",
            )

            function_calls = response.function_calls or []
            if not function_calls:
                research_notes = response.text or ""
                prog.info(
                    f"Stage 1 research complete after {turn} turn(s) and {len(ctx.tool_calls_log)} tool call(s)."
                )
                break

            if response.candidates and response.candidates[0].content:
                contents.append(response.candidates[0].content)

            response_parts: list[types.Part] = []
            for fc in function_calls:
                tool_name = fc.name or ""
                tool_args = dict(fc.args) if fc.args else {}
                tool_output = ctx.dispatch(tool_name, tool_args)
                tool_results_transcript.append(
                    {"tool": tool_name, "args": tool_args, "output": tool_output}
                )
                response_parts.append(
                    types.Part.from_function_response(name=tool_name, response=tool_output)
                )

            contents.append(types.Content(role="user", parts=response_parts))

        # Safety net: if the model exited without calling documents/overview, ensure basic grounding
        if not ctx.tool_calls_log:
            tool_results_transcript.append(
                {"tool": "get_regatta_overview", "args": {}, "output": ctx.dispatch("get_regatta_overview", {})}
            )
            tool_results_transcript.append(
                {"tool": "get_event_documents", "args": {}, "output": ctx.dispatch("get_event_documents", {})}
            )
            if request.phase == "end_of_day":
                tool_results_transcript.append(
                    {"tool": "get_race_results", "args": {}, "output": ctx.dispatch("get_race_results", {})}
                )

        # Safety net: if weather is eligible and coordinates were resolved, ensure weather tool runs once
        if weather_target.eligible and not ctx._weather_attempted:
            fallback_coords = ctx._resolved_coords or (
                (ctx._doc_coordinates[0].latitude, ctx._doc_coordinates[0].longitude)
                if ctx._doc_coordinates
                else None
            )
            if fallback_coords is not None:
                w_args = {
                    "latitude": fallback_coords[0],
                    "longitude": fallback_coords[1],
                    "target_date": weather_target.target_date,
                    "timezone": "America/New_York",
                    "first_warning_time": weather_target.first_warning_time,
                }
                tool_results_transcript.append(
                    {"tool": "get_weather_forecast", "args": w_args, "output": ctx.dispatch("get_weather_forecast", w_args)}
                )

        # Safety net: on pre_regatta, ensure daily aggregation weather runs once when coordinates exist
        if (
            request.phase == "pre_regatta"
            and not ctx._daily_weather_attempted
            and (self._custom_weather_provider or isinstance(self.client, genai.Client))
        ):
            fallback_coords = ctx._resolved_coords or (
                (ctx._doc_coordinates[0].latitude, ctx._doc_coordinates[0].longitude)
                if ctx._doc_coordinates
                else None
            )
            if fallback_coords is not None:
                dw_args: dict[str, Any] = {
                    "latitude": fallback_coords[0],
                    "longitude": fallback_coords[1],
                    "timezone": "America/New_York",
                }
                tool_results_transcript.append(
                    {
                        "tool": "get_daily_regatta_weather",
                        "args": dw_args,
                        "output": ctx.dispatch("get_daily_regatta_weather", dw_args),
                    }
                )

        # Safety net: if tides are eligible and coordinates were resolved, ensure NOAA tide/current tool runs once
        if (
            tidal_target_date
            and not ctx._tides_attempted
            and (self._custom_tide_fetcher or isinstance(self.client, genai.Client))
        ):
            fallback_coords = ctx._resolved_coords or (
                (ctx._doc_coordinates[0].latitude, ctx._doc_coordinates[0].longitude)
                if ctx._doc_coordinates
                else None
            )
            if fallback_coords is not None:
                t_args = {
                    "lat": fallback_coords[0],
                    "lon": fallback_coords[1],
                    "race_date": tidal_target_date,
                    "window_start": tidal_win_start,
                    "window_end": tidal_win_end,
                }
                tool_results_transcript.append(
                    {"tool": "get_tidal_current_brief", "args": t_args, "output": ctx.dispatch("get_tidal_current_brief", t_args)}
                )

        # Safety net: if competitor feedback is eligible (boat-specific end_of_day or Day 2+ pre_day), ensure local feedback folder is checked once
        if allow_results and has_boat_focus and not ctx._feedback_attempted:
            tool_results_transcript.append(
                {"tool": "get_competitor_feedback", "args": {}, "output": ctx.dispatch("get_competitor_feedback", {})}
            )

        # Safety net: on boat-specific end_of_day, always check once for Day N's saved pre_day written race plan
        if request.phase == "end_of_day" and has_boat_focus and not ctx._pre_race_plan_attempted:
            tool_results_transcript.append(
                {"tool": "get_pre_race_plan", "args": {}, "output": ctx.dispatch("get_pre_race_plan", {})}
            )

        # Safety net: on boat-specific end_of_day, always check once for Day N's Vakaros telemetry CSV
        if request.phase == "end_of_day" and has_boat_focus and not ctx._telemetry_attempted:
            tool_results_transcript.append(
                {"tool": "get_race_telemetry", "args": {}, "output": ctx.dispatch("get_race_telemetry", {})}
            )

        # Safety net: if a boat tuning guide is linked on pre_day/pre_regatta, ensure it ran (and re-run if weather arrived after initial call)
        if has_boat_tuning and (
            not ctx._boat_setup_attempted
            or (
                ctx._weather_briefing is not None
                and bool(ctx._weather_briefing.timeline)
                and not ctx._boat_setup_matched_with_weather
            )
        ):
            tool_results_transcript.append(
                {"tool": "get_boat_tuning_setup", "args": {}, "output": ctx.dispatch("get_boat_tuning_setup", {})}
            )

        stage2_weather_clause = ""
        if ctx._weather_briefing is not None:
            w_res_lbl = "1-hour" if ctx._weather_briefing.timeline_resolution == "1h" else "15-minute"
            stage2_weather_clause = (
                f"- WEATHER BRIEFING RULE ({ctx._weather_briefing.forecast_context}, {w_res_lbl} timeline): Populate "
                "`weather_commentary.headline_summary` (2-3 crisp sentences covering wind range/trend in knots, "
                "direction shift tendency, gusts, temperature, visibility, and any alerts) and "
                "`weather_commentary.tactical_notes` (3-5 concrete sailboat-racing takeaways: sail selection/rig tune, "
                "persistent/oscillating shift cues, visibility/squall watch, and crew gear). "
                "Also fold key weather-driven preparation items into `action_items` (and `next_day_preview` for end_of_day). "
                f"(Authoritative {w_res_lbl} telemetry and official alerts are attached deterministically in Python.)\n"
            )
        elif request.phase == "pre_regatta" and ctx._daily_weather is not None:
            stage2_weather_clause = (
                "- DAILY REGATTA WEATHER OUTLOOK RULE (pre_regatta): Populate `weather_commentary.headline_summary` "
                "(2-3 crisp sentences summarizing daily wind speed/direction in knots, low/high temperatures in °F, "
                "and precipitation volume/risk across the scheduled race days) and `weather_commentary.tactical_notes` "
                "(3-5 practical pre-regatta prep bullets covering expected sail inventory/rig prep, clothing/foul-weather "
                "gear, and day-to-day breeze shifts). Fold key weather-prep items into `action_items`. "
                "(Authoritative daily aggregation tables from OpenWeatherMap One Call API 4.0 timeline/1day are attached deterministically in Python.)\n"
            )
        else:
            stage2_weather_clause = "- WEATHER BRIEFING RULE: No weather forecast data was fetched; set `weather_commentary` to null.\n"

        stage2_tidal_clause = ""
        if ctx._tidal_current_briefing is not None:
            tb = ctx._tidal_current_briefing
            if tb.tactical_weighting == "bathymetry_modeled_current" and tb.modeled_currents is not None:
                mc = tb.modeled_currents
                nearest_str = (
                    f"{tb.nearest_current_distance_nm:.2f} nm"
                    if tb.nearest_current_distance_nm is not None
                    else "unavailable"
                )
                spot_lines = []
                for sp in mc.spot_currents[:8]:
                    s_parts = [
                        f"{s.slot}={s.speed_kts:.2f}kt@{s.set_deg:.0f}°T({s.set_cardinal})"
                        if s.set_deg is not None
                        else f"{s.slot}=slack"
                        for s in sp.samples
                    ]
                    spot_lines.append(
                        f"    * {sp.name} ({sp.depth_m:.1f} m / {sp.depth_ft:.0f} ft, lag ~{sp.turn_lag_min:.0f}m): "
                        + ", ".join(s_parts)
                        + f" | peak {sp.peak_speed_kts:.2f} kt @ {sp.peak_time_label}"
                    )
                spots_block = "\n".join(spot_lines)
                stage2_tidal_clause = (
                    f"- TACTICAL TIDE & CURRENT BRIEF RULE — BATHYMETRY-MODELED CURRENT MODE (Race Date: {tb.race_date}, "
                    f"Window: {tb.window_start_hhmm}–{tb.window_end_hhmm}): Nearest NOAA current station is {nearest_str} away "
                    f"(> {tb.current_proximity_threshold_nm:.2f} nm), so a boat-specific 2D bathymetry hydraulic model "
                    f"({mc.dem_source}, regime={mc.regime}, grid ~{mc.grid_resolution_m:.0f} m, deep-channel lag {mc.deep_channel_lag_min:.0f} min) "
                    f"was solved over the racing area using NOAA 6-minute tides ({mc.tide_station_id}) and regional Bay forcing ({mc.bay_current_station_id}).\n"
                    f"  * Modeled Relief Summary: Deep channel avg {mc.deep_channel_mean_kts:.2f} kt vs. shallow nearshore avg "
                    f"{mc.shallow_mean_kts:.2f} kt (~{mc.shoreline_relief_pct:.0f}% shallow current relief; deep channel turns ~{mc.turn_lag_spread_min:.0f} min later than shallows).\n"
                    f"  * Modeled Mark/Zone Vectors:\n{spots_block}\n"
                    "  * FORMATTING STYLE (CRITICAL FOR READABILITY): Write EACH of the four fields below as 3–4 short, scannable bullet lines separated by '\\n'. "
                    "Start every bullet with a short bold lead-in label followed by a colon (e.g., '- **12:00–13:30 (Ebb):** ...', '- **Race 1 (Ebb SE):** ...', '- **Harbor Start (1SC):** ...', '- **Drift Check:** ...'). "
                    "Keep every bullet to ONE crisp sentence (<= 22 words). Summarize speed ranges and key marks only—do NOT dump full mark-by-mark parenthetical lists (the mark table and hourly maps are on the Details page). "
                    "State the unvalidated model estimate / pre-start drift check caveat concisely once rather than repeating boilerplate across all four boxes.\n"
                    "  Populate `tidal_tactical_analysis` into these EXACT four fields:\n"
                    f"  1. `race_window_timeline`: 3–4 chronological time-block bullets covering NOAA Tide High/Low turns, modeled flood/ebb ranges, and shallow-vs-channel turn lag (~{mc.turn_lag_spread_min:.0f} min) during {tb.window_start_hhmm}–{tb.window_end_hhmm}.\n"
                    "  2. `starting_strategy_and_line_bias`: 3 concise bullets covering candidate starting zones (citing SI marks), wind-vs-current line bias / OCS vs. sag-back risk, and a pre-start drift check.\n"
                    "  3. `upwind_downwind_relief_strategy`: 3 concise bullets contrasting shallow shoreline relief "
                    f"(~{mc.shoreline_relief_pct:.0f}% slower) against adverse current vs. deep-channel conveyor boost on favorable legs and mid-race turn timing.\n"
                    "  4. `observed_vs_predicted_anomaly`: 2–3 concise bullets covering NOAA tide & distant regional station context, live PORTS (if available), and a brief model-estimate / wind-runoff verification note.\n"
                    "  (Authoritative NOAA tables, modeled mark currents, and hourly map snapshots are attached deterministically in Python — map visuals live on the Tides & Currents Details page.)\n"
                )
            elif tb.tactical_weighting == "tide_primary_current_summary":
                nearest_str = (
                    f"{tb.nearest_current_distance_nm:.2f} nm"
                    if tb.nearest_current_distance_nm is not None
                    else "unavailable"
                )
                stage2_tidal_clause = (
                    f"- TACTICAL TIDE & CURRENT BRIEF RULE — TIDE-PRIMARY MODE (Race Date: {tb.race_date}, Window: "
                    f"{tb.window_start_hhmm}–{tb.window_end_hhmm}): NO NOAA current prediction station is within "
                    f"{tb.current_proximity_threshold_nm:.2f} nm of the race course (nearest current station is "
                    f"{nearest_str} away). Weight tactical guidance PRIMARILY toward the TIDAL PREDICTIONS "
                    "(MLLW heights, rising vs. falling stage, High/Low turn & slack timing, water depth/shoaling), "
                    "and ONLY SUMMARIZE the distant current station(s) and their POTENTIAL regional impact (always "
                    "citing station distance in nm and recommending an on-water pre-start drift check instead of "
                    "over-relying on distant current numbers). Format EACH of the four fields below as 2–4 short, scannable "
                    "bullet lines separated by '\\n', starting each bullet with a bold lead-in label followed by a colon "
                    "(e.g., '- **12:00–14:00 (Ebb):** ...', '- **Drift Check:** ...') and keeping each bullet to ONE crisp sentence (<= 22 words). "
                    "Populate `tidal_tactical_analysis` into these EXACT four fields:\n"
                    f"  1. `race_window_timeline`: Lead chronologically with Tide High/Low turns, MLLW heights, and "
                    f"rising/falling stages during {tb.window_start_hhmm}–{tb.window_end_hhmm}; follow with a concise "
                    f"1–2 sentence summary of the distant current station(s) ({nearest_str} away) as approximate regional context.\n"
                    "  2. `starting_strategy_and_line_bias`: Base starting strategy primarily on the tidal stage "
                    "(rising vs. falling water and turn timing) and briefly summarize the POTENTIAL line bias / OCS "
                    "vs. sag-back impact suggested by the distant current station against the forecast wind. Explicitly "
                    "advise a pre-start on-water drift check (e.g., RC boat anchor line or pin/mark wake) to confirm actual line set.\n"
                    "  3. `upwind_downwind_relief_strategy`: Weight upwind/downwind tactics toward tidal water height, "
                    "shoal/depth clearance, shoreline access, and mid-race tide-turn timing; briefly summarize the "
                    "POTENTIAL shoreline relief vs. channel flow impact from the distant current without prescribing false precision.\n"
                    "  4. `observed_vs_predicted_anomaly`: Compare live PORTS meter readings (if available—explicitly "
                    "noting its distance in nm if > 0.25 nm so it is treated as a regional bay-wide trend only; "
                    "otherwise note that live nowcast is unavailable or race date is in the future) and recent wind/runoff "
                    "context against predictions.\n"
                    "  (Authoritative NOAA stations, tide events, current turns, hourly curves, and live PORTS readings are attached deterministically in Python.)\n"
                )
            else:
                local_ids = ", ".join(
                    f"{cs.station.station_id} ({cs.station.distance_nm:.2f} nm)"
                    for cs in tb.current_stations
                    if cs.is_local_to_course
                )
                distant_ids = ", ".join(
                    f"{cs.station.station_id} ({cs.station.distance_nm:.2f} nm)"
                    for cs in tb.current_stations
                    if not cs.is_local_to_course
                )
                secondary_note = (
                    f" Treat distant secondary station(s) ({distant_ids}) as broad regional context only."
                    if distant_ids
                    else ""
                )
                stage2_tidal_clause = (
                    f"- TACTICAL TIDE & CURRENT BRIEF RULE — LOCAL CURRENT + TIDE MODE (Race Date: {tb.race_date}, Window: "
                    f"{tb.window_start_hhmm}–{tb.window_end_hhmm}; local current station(s) <= "
                    f"{tb.current_proximity_threshold_nm:.2f} nm: {local_ids}):{secondary_note} "
                    "Populate `tidal_tactical_analysis` with a concise, actionable Tactical Tide & Current Brief—format EACH "
                    "of the four fields below as 2–4 short bullet lines separated by '\\n' with a bold lead-in label followed by a colon "
                    "(e.g., '- **12:00–14:00 (Flood):** ...', '- **Pin vs. Boat:** ...'), ONE crisp sentence (<= 22 words) per bullet:\n"
                    f"  1. `race_window_timeline`: Chronological summary of tide turns, slack-water windows, and peak "
                    f"flood/ebb velocities (in knots and °T) occurring during {tb.window_start_hhmm}–{tb.window_end_hhmm}.\n"
                    "  2. `starting_strategy_and_line_bias`: Cross-reference current set/drift against the forecast wind "
                    "direction to identify current-induced line bias (pin vs. boat end), OCS/over-early risk when current "
                    "pushes toward the windward mark, or sag-back risk when current sets away from the line.\n"
                    "  3. `upwind_downwind_relief_strategy`: Identify whether to favor shallow shoreline relief against an "
                    "adverse current or play the main channel conveyor belt for maximum favorable boost on upwind and "
                    "downwind legs, noting timing shifts if the tide turns mid-race.\n"
                    "  4. `observed_vs_predicted_anomaly`: Compare live PORTS meter readings (if available; otherwise note "
                    "that live nowcast is unavailable or race date is in the future) and recent wind/runoff context "
                    "against the harmonic table to flag if the current is running early, late, or stronger/weaker than predicted.\n"
                    "  (Authoritative NOAA stations, tide events, current turns, hourly curves, and live PORTS readings are attached deterministically in Python.)\n"
                )
        else:
            stage2_tidal_clause = "- TACTICAL TIDE & CURRENT BRIEF RULE: No NOAA tide/current data was fetched; set `tidal_tactical_analysis` to null.\n"

        stage2_feedback_clause = ""
        if ctx._feedback_payload and ctx._feedback_payload.get("entries"):
            fb_count = int(ctx._feedback_payload.get("feedback_count", 0))
            fb_days = ctx._feedback_payload.get("days_covered") or []
            fb_days_label = ", ".join(f"Day {d}" for d in fb_days) if fb_days else (request.target_date or "this day")
            if request.phase == "end_of_day":
                stage2_feedback_clause = (
                    f"- COMPETITOR FEEDBACK RULE (POST-RACE DEBRIEF — {fb_count} submission(s), {fb_days_label}):\n"
                    "  1. RACE DAY SUMMARY (`executive_summary`): You MUST weave key competitor on-water feedback "
                    "(observed wind/current conditions, decisive tactical moments, and the main crew takeaway) directly "
                    "into `executive_summary` alongside the day's official standings/results.\n"
                    "  2. DEDICATED FEEDBACK SECTION (`competitor_feedback`): Populate `summary` (connecting competitor "
                    "observations with official finishes/standings), `observed_conditions`, `tactical_and_execution_themes`, "
                    "`coaching_recommendations` (actionable adjustments for the next race day), and per-boat "
                    "`competitor_notes` (preserving each boat's `boat_name`, `day_number`, `race_date`, `source_file`, "
                    "`crew_summary`, `conditions_observed`, `race_highlights`, and `key_takeaways`).\n"
                    "  3. Reconcile day-local race labels in raw notes (e.g., 'race 1' on Day 2) with cumulative series "
                    "race numbers (e.g., Race 3) when official results clarify the mapping, and clean obvious spelling "
                    "typos from raw notes without inventing facts.\n"
                    "  4. Fold concrete boat-prep, trim, or tactical debrief follow-ups from feedback into `action_items` "
                    "and `next_day_preview` where helpful.\n"
                    "  (Deterministic counts, scope, days_covered, and source_files are stamped in Python.)\n"
                )
            elif request.phase == "pre_day":
                stage2_feedback_clause = (
                    f"- COMPETITOR FEEDBACK RULE (ALL PREVIOUS RACE DAYS — {fb_count} submission(s) across {fb_days_label}):\n"
                    "  1. PREVIOUS DAY SUMMARY (`previous_day_summary`): Incorporate concise highlights and lessons "
                    "learned from previous days' competitor feedback alongside entering standings (keep `executive_summary` "
                    "strictly focused on TODAY's upcoming race day).\n"
                    "  2. DEDICATED PRIOR-DAY FEEDBACK SECTION (`competitor_feedback`): Synthesize cumulative lessons "
                    f"across all previous completed race days ({fb_days_label}) into `summary`, `observed_conditions` "
                    "(local venue wind/shift/puff/current tendencies observed on prior days), "
                    "`tactical_and_execution_themes` (recurring patterns on starts, lanes, trim, speed, traffic), "
                    "`coaching_recommendations` (actionable priorities tailored to TODAY's forecast weather & NOAA "
                    "tide/current), and chronological per-day/per-boat `competitor_notes` (always setting each note's "
                    "`day_number`, `race_date`, `boat_name`, and `source_file`).\n"
                    "  3. Fold carry-forward tactical, trim, and boat-prep reminders from previous days' feedback into "
                    "today's `action_items` (dock-out checklist) and cross-reference prior venue observations with "
                    "today's weather/tidal brief when relevant.\n"
                    "  (Deterministic counts, scope, days_covered, and source_files are stamped in Python.)\n"
                )
        else:
            stage2_feedback_clause = (
                "- COMPETITOR FEEDBACK RULE: No competitor feedback files matched this briefing; "
                "set `competitor_feedback` to null.\n"
            )

        # Stage 2: Streaming Structured Outputs synthesis into RegattaBriefing Pydantic schema
        stage2_results_clause = (
            "- STRICT PRE-RACE RULE: NO races have occurred yet. `results_recap` MUST be `[]` and "
            "`previous_day_summary` MUST be `\"\"`. Do NOT claim any race day is completed.\n"
            if not allow_results
            else (
                f"- STRICT RESULTS SCOPE: Include cumulative standings ONLY through Day {cutoff_day}. "
                f"Never reference races after Day {cutoff_day}.\n"
                if cutoff_day is not None
                else ""
            )
        )
        stage2_phase_layout_clause = ""
        if request.phase == "pre_day":
            stage2_phase_layout_clause = (
                "- PRE-DAY LAYOUT RULE: Set `fleet_summary` to null (do not include an Entered Fleet Summary). "
                "Keep `executive_summary` strictly about TODAY's upcoming race day with NO previous-day recap. "
                + (
                    f"Put the previous-day recap (covering Days 1..{cutoff_day}) in `previous_day_summary` "
                    "and entering standings in `results_recap`.\n"
                    if allow_results and cutoff_day
                    else "Leave `previous_day_summary` empty (`\"\"`) since Day 1 has no prior race day.\n"
                )
            )
        elif request.phase == "end_of_day":
            stage2_phase_layout_clause = (
                "- END-OF-DAY LAYOUT RULE: Set `fleet_summary` to null, `course_info` to null, and "
                "`previous_day_summary` to `\"\"`. Leave `next_day_logistics` planning lists empty (`[]`) "
                "since Course/Marks/Diagrams and Race Logistics for Planning are omitted on end-of-day recaps "
                "(capture protest/penalty deadlines in `post_race_deadlines` and post-race tasks in `action_items`).\n"
            )
        stage2_class_clause = ""
        if regatta.boat_class:
            stage2_class_clause = (
                f"- DESIGNATED CLASS FOCUS: `{regatta.boat_class}`. Frame the headline, executive_summary, "
                f"next_day_logistics, action_items, and next_day_preview specifically for {regatta.boat_class} competitors. "
                f"Highlight {regatta.boat_class}-specific rules/amendments, exclude rules that apply solely to other classes"
                + (
                    f", and include ONLY the {regatta.boat_class} division in results_recap.\n"
                    if allow_results
                    else ".\n"
                )
            )

        stage2_boat_setup_clause = ""
        if ctx._boat_setup_briefing is not None:
            bs = ctx._boat_setup_briefing
            if bs.forecast_matched:
                pb_name = bs.primary_band.band_name if bs.primary_band else "matched"
                stage2_boat_setup_clause = (
                    f"- BOAT SETUP & TUNING RULE (Boat: `{bs.boat_name}`, Guide: `{bs.tuning_guide_title}`, "
                    f"Primary Band: `{pb_name}`, Forecast: {bs.forecast_wind_summary}):\n"
                    "  Populate `boat_setup_commentary` with actionable, crew-ready guidance strictly grounded in the "
                    "matched tuning guide tool output:\n"
                    "  1. `setup_headline`: 2-3 crisp sentences giving the dock-out rig tune call, dynamic wind-strength "
                    "sail/batten selection (boat carries all sails and chooses by wind strength), and key wind-pattern focus.\n"
                    "  2. `dock_out_rig_plan`: 3-5 concrete dock-side settings (exact Loos gauge / shroud tensions / turns, "
                    "top batten choice, headstay sag / halyard marks, and any boat custom notes).\n"
                    "  3. `on_water_transition_plan`: 3-5 concrete adaptations for the detected forecast patterns "
                    "(building/dying breeze transitions, puff/lull halyard-vs-cunningham & traveler calls, shift response, "
                    "speed thresholds, and wind-against-tide chop/sea-state adjustments).\n"
                    "  4. `sail_and_crew_setup`: 3-5 concrete mainsail, jib lead/turning-block, spinnaker/downwind, "
                    "sail-selection, and crew weight highlights.\n"
                    "  5. Fold 1-3 concrete dock-side rig/sail/batten prep items into `action_items`.\n"
                    "  (Authoritative tuning guide numbers, wind bands, sail selection rules, and matched pattern citations are attached deterministically in Python.)\n"
                )
            else:
                stage2_boat_setup_clause = (
                    f"- BOAT SETUP & TUNING RULE — BASE REFERENCE MODE (Boat: `{bs.boat_name}`, Guide: `{bs.tuning_guide_title}`):\n"
                    "  No live wind forecast is available yet for this race window. Populate `boat_setup_commentary` with:\n"
                    "  1. `setup_headline`: 2 concise sentences summarizing base rig setup readiness and noting that final "
                    "wind-band tune and sail/batten selection will be locked in once the 48-hour forecast arrives.\n"
                    "  2. `dock_out_rig_plan`: 2-4 dock-side base shroud tension and halyard/batten readiness checks "
                    "(omit rarely-changing static dimensions like mast butt, J, forestay length, rake, and pre-bend, "
                    "which live on the Quick-Tune Reference page).\n"
                    "  3. `on_water_transition_plan`: 2-3 reminder bullets on key wind-speed crossover thresholds from the guide.\n"
                    "  4. `sail_and_crew_setup`: 2-3 bullets summarizing sail inventory & batten readiness across wind ranges.\n"
                    "  (Base rig measurements, sail selection rules, and Quick-Tune reference bands are attached deterministically in Python.)\n"
                )
        else:
            stage2_boat_setup_clause = (
                "- BOAT SETUP & TUNING RULE: No boat tuning configuration is active for this briefing; "
                "set `boat_setup_commentary` to null.\n"
            )

        stage2_end_of_day_results_clause = ""
        if request.phase == "end_of_day" and allow_results:
            if regatta.boat_name:
                stage2_end_of_day_results_clause = (
                    f"- END-OF-DAY RACE IMPACT RULE (`results_recap` — Standings & Race Results Recap for `{regatta.boat_name}`):\n"
                    "  Use the deterministic `race_analytics` returned by `get_race_results` (never guess rank math or point gaps):\n"
                    "  Create one `RaceImpactNote` in `race_by_race_impact` for EACH RACE SAILED ON THIS RACE DAY "
                    "(use `race_analytics.today_race_numbers` when populated; otherwise cover each completed race if Day 1 "
                    "or if the day's race split is unknown).\n"
                    f"  1. PRIMARY FOCUS — `{regatta.boat_name}` IMPACT (`target_boat_impact` — REQUIRED even when no competitor "
                    "feedback file exists; ground strictly in `race_analytics.race_progression[*].target_boat_race`): "
                    f"Lead each race's analysis with `{regatta.boat_name}`'s exact finish/penalty, rank shift (entering vs. "
                    "after that race), throwout activation/drop status, and net points impact.\n"
                    f"  2. SECONDARY FOCUS — RIVAL & FLEET CONTEXT IMPACTING `{regatta.boat_name}` (`overall_impact` — ground "
                    "strictly in `race_analytics.race_progression[*].nearby_rival_race_results`, `podium`, and `notable_movers`): "
                    f"Focus primarily on how adjacent rivals' finishes in that race impacted `{regatta.boat_name}`'s standings "
                    "battle (e.g., boats immediately ahead pulling away or opening doors, boats immediately behind closing in "
                    "or dropping back, throwout activation shifting nearby positions), followed by a concise note on the race "
                    "winner or fleet lead where relevant.\n"
                    f"  3. DAY-LEVEL SUMMARY (`results_recap[i].target_boat_day_impact` — REQUIRED for `{regatta.boat_name}`): "
                    "Write a concise 2-3 sentence coach synthesis of how today's races combined impacted the boat's overall "
                    "standing (entering vs. exiting rank and net points, throwout activated/burned and points saved, exact "
                    "gaps to the boats immediately ahead and behind, and strategic takeaway for the next race day).\n"
                )
            else:
                stage2_end_of_day_results_clause = (
                    "- END-OF-DAY RACE IMPACT RULE (`results_recap` — Standings & Race Results Recap):\n"
                    "  Use the deterministic `race_analytics` returned by `get_race_results` (never guess rank math or point gaps):\n"
                    "  1. RACE-BY-RACE OVERALL IMPACT (`race_by_race_impact`): Create one `RaceImpactNote` for EACH RACE "
                    "SAILED ON THIS RACE DAY (use `race_analytics.today_race_numbers` when populated; otherwise cover each "
                    "completed race if Day 1 or if the day's race split is unknown). In `overall_impact`, explain concretely "
                    "how that race shaped overall division standings (race podium/winners, lead or podium changes, notable "
                    "climbers/sliders, point-spread shifts, and throwout activation/changes).\n"
                    "  2. BOAT-SPECIFIC IMPACT: No target boat is configured; set `target_boat_day_impact` and each "
                    "`RaceImpactNote.target_boat_impact` to null.\n"
                )

        stage2_strategic_clause = ""
        if request.phase == "pre_day":
            target_frame = (
                f"Tailor all coaching advice specifically for `{regatta.boat_name}`"
                + (f" ({regatta.boat_class})" if regatta.boat_class else "")
                if regatta.boat_name
                else (
                    f"Frame all coaching advice for a competitive crew racing in `{regatta.boat_class}`"
                    if regatta.boat_class
                    else "Frame all coaching advice for a competitive crew racing in this regatta"
                )
            )
            conditions_basis = (
                "Synthesize today's fetched weather forecast (wind range, building/dying trend, persistent vs. "
                "oscillating shifts, gusts/puffs, chop, alerts), NOAA tides/currents, course geometry, boat tuning, "
                "prior-day feedback, and rival tendencies into unified leg-specific calls (do NOT copy-paste weather "
                "or tide bullets verbatim)."
                if ctx._weather_briefing is not None
                else "No live 48-hour forecast was fetched yet; synthesize venue/course geometry, NOAA tide/current "
                "dynamics, boat tuning, prior-day venue tendencies, and rival positioning, noting key race-morning "
                "wind/drift checks to confirm before the start."
            )
            boats_basis = (
                "Ground `boats_to_watch` strictly in `race_analytics.boats_to_watch_candidates` from `get_race_results` "
                "(include 2-5 prioritized boats across fleet leaders/benchmarks, direct rivals immediately ahead/behind "
                "with exact point gaps, tie status, and throwout-burned vs. clean-drop risk, plus in-form recent-race movers). "
                "Never invent scores or competitors not present in tool outputs."
                if allow_results
                else "No races have been completed yet (Day 1). Ground `boats_to_watch` strictly in `get_fleet_entries` "
                "(notable entered boats, fleet depth, local club competition, and adjacent starting-sequence fleets) "
                "if available, without fabricating any race results or standings."
            )
            stage2_strategic_clause = (
                f"- PRE-RACE STRATEGIC CONSIDERATIONS RULE (Written Race Plan & Process Goals — `strategic_considerations`): {target_frame}.\n"
                "  Populate `strategic_considerations` with a coach-authored written race plan:\n"
                "  1. `coach_overview`: 2-3 crisp sentences summarizing the day's overarching tactical game plan "
                "(combining expected conditions, risk profile, and fleet positioning).\n"
                "  2. `process_goals`: 3-5 controllable, execution-focused goals that will be graded in tonight's "
                "Plan Execution Review (e.g., 'Conquer the pin start with clean air and full pace at the gun', "
                "'Keep active and lazy jib sheets separated on every tack — zero winch overrides'). STRICTLY PROHIBIT "
                "finish-place or standings outcomes (never write 'finish top 3', 'win Race 4', or 'beat Boat X').\n"
                "  3. `start_strategy`: 2-4 concrete pre-start and starting calls combining wind shift/bias, current "
                "set/drift, line sight & time-distance checks, lane protection, and rival positioning.\n"
                "  4. `beat_plan`: 2-4 concrete upwind tactical calls combining favored side, persistent vs. oscillating "
                "shift response, pressure/current relief lanes, trim/mode transitions, and cover/leverage against key rivals.\n"
                "  5. `run_plan`: 2-4 concrete downwind tactical calls combining gybe timing on shifts vs. pressure lanes, "
                "puff/lull steering/trim modes, favorable current conveyor vs. chop, and leeward mark/gate approach & traffic.\n"
                f"  ({conditions_basis})\n"
                f"  6. `boats_to_watch`: 2-5 prioritized `BoatToWatch` objects (`boat_name`, `watch_category`, "
                f"`standing_or_context`, and concrete on-water `tactical_guidance`). {boats_basis}\n"
            )
        else:
            stage2_strategic_clause = (
                "- STRATEGIC CONSIDERATIONS RULE: Set `strategic_considerations` to null "
                "(only populated on pre_day briefings).\n"
            )

        stage2_plan_review_clause = ""
        if (
            request.phase == "end_of_day"
            and ctx._pre_race_plan_payload
            and ctx._pre_race_plan_payload.get("available")
        ):
            has_fb = bool(ctx._feedback_payload and ctx._feedback_payload.get("entries"))
            has_tel = ctx._race_telemetry_briefing is not None
            has_goals = bool(ctx._pre_race_plan_payload.get("has_process_goals"))
            if has_fb and has_tel:
                fb_status_note = (
                    "BOTH competitor debrief notes (`get_competitor_feedback`) AND Vakaros GPS/IMU race telemetry "
                    "(`get_race_telemetry`) WERE loaded — ground every grade and Start/Beat/Run assessment in BOTH "
                    "sources plus official `get_race_results` (citing actual SOG, drift `COG-HDG`, start acceleration, "
                    "and tack speed-loss metrics where relevant). For any goal NOT observable in either debrief notes "
                    "or telemetry, mark status `\"unobserved\"` and ask a concrete crew debrief question."
                )
            elif has_tel:
                fb_status_note = (
                    "Vakaros GPS/IMU race telemetry (`get_race_telemetry`) WAS loaded (though crew debrief notes are "
                    "absent) — ground Start/Beat/Run assessments and speed/maneuver/drift-observable goals strictly in "
                    "`get_race_telemetry` and official `get_race_results`. For crew/sail-handling goals not directly "
                    "observable in GPS/IMU telemetry, mark status `\"unobserved\"` with a concrete debrief question."
                )
            elif has_fb:
                fb_status_note = (
                    "Competitor debrief notes WERE loaded via `get_competitor_feedback` — ground every grade and leg "
                    "assessment strictly in those notes plus official `get_race_results`. For any goal or leg NOT "
                    "addressed in the debrief notes, mark status `\"unobserved\"` and ask a concrete crew debrief question."
                )
            else:
                fb_status_note = (
                    "NO competitor debrief notes were found for today (and no race telemetry CSV was loaded). "
                    "Mark on-water execution process goals `\"unobserved\"` with a concrete crew debrief question in "
                    "`assessment` (ONLY grade `\"missed\"` if official `get_race_results` directly contradicts a "
                    "score-observable goal such as OCS/DNF/DSQ). Never fabricate starts, shifts, tacks, gybes, or mark roundings!"
                )
            goals_tel_hint = (
                " When `get_race_telemetry` provides relevant evidence (e.g., start SOG/+30s accel, leg SOG/peak, "
                "distance ratio, drift `COG-HDG`, heel/board splits, or tack speed loss/recovery), explicitly cite "
                "those exact metrics inside `assessment` alongside crew debrief notes."
                if has_tel
                else ""
            )
            goals_rule = (
                "  3. `process_goal_checks`: Create EXACTLY ONE `ProcessGoalCheck` per morning goal in "
                "`get_pre_race_plan.strategic_considerations.process_goals`, preserving the morning goal text and "
                "grading `status` honestly (`achieved`, `partial`, `missed`, or `unobserved`) with a concise grounded "
                f"`assessment`.{goals_tel_hint}\n"
                if has_goals
                else "  3. `process_goal_checks`: The loaded Day N pre-day JSON is a legacy plan with NO `process_goals`; "
                "leave `process_goal_checks` empty (`[]`) — do NOT fabricate morning process goals.\n"
            )
            unobs_basis = "neither crew notes nor telemetry" if has_tel else "crew notes do not"
            stage2_plan_review_clause = (
                f"- POST-RACE PLAN EXECUTION REVIEW RULE (`plan_execution_review` — comparing today against "
                f"`{ctx._pre_race_plan_payload.get('source_pre_day_file')}`):\n"
                "  Measure today's execution honestly against the morning written race plan returned by `get_pre_race_plan`:\n"
                "  1. `overall_execution_summary`: 2-3 crisp sentences synthesizing how closely the crew executed the "
                "morning framework (and noting any forecast-vs-observed conditions differences).\n"
                "  2. `start_execution`, `beat_execution`, `run_execution`: Concise coaching evaluation of starts, "
                "upwind beats, and downwind runs directly against the morning `start_strategy`, `beat_plan`, and "
                f"`run_plan` (or legacy `weather_strategy`). If {unobs_basis} cover a leg, state clearly that it "
                "was unobserved and pose a specific debrief question for the crew.\n"
                + goals_rule
                + "  4. `carry_forward_focus`: 2-3 concrete process adjustments for the next race day's written race plan "
                "(distinct from broader debrief themes in `competitor_feedback.coaching_recommendations`).\n"
                f"  5. HONEST GRADING GUARDRAIL: {fb_status_note}\n"
                "  (`source_pre_day_file` is stamped deterministically in Python.)\n"
            )
        else:
            stage2_plan_review_clause = (
                "- PLAN EXECUTION REVIEW RULE: No Day N morning pre_day race plan was loaded (or non-end_of_day phase); "
                "set `plan_execution_review` to null.\n"
            )

        stage2_telemetry_clause = ""
        if request.phase == "end_of_day" and ctx._race_telemetry_briefing is not None:
            rt = ctx._race_telemetry_briefing
            stage2_telemetry_clause = (
                f"- VAKAROS RACE TELEMETRY RULE (`telemetry_commentary` — {len(rt.races)} race(s) tracked for "
                f"`{rt.boat_name}`, {rt.racing_distance_nm} nm, peak {rt.overall_max_sog_kts} kt):\n"
                "  Populate `telemetry_commentary` grounded strictly in `get_race_telemetry` (cross-referenced with "
                "results and crew debrief notes):\n"
                "  1. `headline_summary`: 2-3 crisp sentences synthesizing what the Vakaros GPS/IMU log shows "
                "(courses sailed, pace/peak speeds, observed current/leeway drift `COG-HDG`, and boat-handling execution).\n"
                "  2. `execution_highlights`: 2-4 quantified strengths confirmed by the data (e.g., high-speed reach legs, "
                "clean tack recovery, distance efficiency).\n"
                "  3. `coaching_observations`: 2-4 quantified improvement opportunities (e.g., start-line speed/deceleration, "
                "upwind distance ratio, tack speed loss, current crab/drift management).\n"
                "  4. Also weave 1-2 key telemetry facts naturally into `executive_summary`.\n"
                "  (All race/leg/maneuver tables, chart series, and GPS track map PNGs are attached deterministically in Python.)\n"
            )
        else:
            stage2_telemetry_clause = (
                "- VAKAROS RACE TELEMETRY RULE: No boat telemetry CSV was loaded; set `telemetry_commentary` to null.\n"
            )

        stage2_prompt = (
            "Synthesize the grounded tool outputs and research notes below into the RegattaBriefing JSON schema.\n"
            "Strict requirements:\n"
            "- All latitude and longitude values MUST be signed decimal degrees (e.g., 38.9737, -76.4811).\n"
            "- Never invent facts, times, or results that are not in the tool outputs.\n"
            "- Include every individual race day in regatta_summary.race_days with YYYY-MM-DD dates.\n"
            "- Make next_day_logistics and action_items concrete, practical, and directly usable by a racer.\n"
            "- Include explicit warnings in data_warnings for any missing documents, unposted results, or coordinate gaps.\n"
            + stage2_results_clause
            + stage2_end_of_day_results_clause
            + stage2_phase_layout_clause
            + stage2_weather_clause
            + stage2_tidal_clause
            + stage2_boat_setup_clause
            + stage2_strategic_clause
            + stage2_plan_review_clause
            + stage2_telemetry_clause
            + stage2_feedback_clause
            + stage2_class_clause
            + "\n"
            f"Requested Phase: {request.phase}\n"
            f"Designated Boat Class: {regatta.boat_class or 'All divisions'}\n"
            f"Designated Boat Name: {regatta.boat_name or 'None'}\n"
            f"Target Date: {request.target_date}\n"
            f"Day Number: {request.day_number} / {request.total_race_days}\n"
            f"Local Timestamp: {now_iso}\n"
            f"Stage 1 Research Notes:\n{research_notes}\n\n"
            f"Tool Execution Evidence (JSON):\n{json.dumps(tool_results_transcript)}"
        )

        structured_response = self._call_model_stream(
            contents=stage2_prompt,
            config=types.GenerateContentConfig(
                system_instruction=(
                    "You are an expert sailing coach and tactical navigator outputting a strictly structured "
                    "RegattaBriefingSynthesis JSON document. Be accurate, concise, tactical, and operationally helpful to "
                    "racing sailors. Whenever NOAA tide and current data is present, synthesize a crisp four-section "
                    "Tactical Tide & Current Brief (Race Window Timeline, Starting Strategy & Line Bias, "
                    "Upwind & Downwind Relief / Conveyor Strategy, and Observed vs. Predicted Anomaly Check) "
                    "cross-referencing current set/drift against forecast wind direction and Sailing Instructions courses."
                ),
                response_mime_type="application/json",
                response_schema=RegattaBriefingSynthesis,
                temperature=0.2,
            ),
            progress=prog,
            label="Stage 2: synthesizing structured briefing JSON",
            timing_bucket="stage2_llm",
        )

        llm_weather_summary = ""
        llm_weather_notes: list[str] = []
        llm_tactical_tidal: TacticalTideCurrentAnalysis | None = None
        llm_boat_setup_commentary: BoatSetupCommentaryDraft | None = None
        llm_telemetry_commentary: RaceTelemetryCommentaryDraft | None = None

        parsed_obj = getattr(structured_response, "parsed", None)
        if isinstance(parsed_obj, RegattaBriefing):
            briefing = parsed_obj
            if briefing.weather_briefing is not None:
                llm_weather_summary = briefing.weather_briefing.headline_summary
                llm_weather_notes = list(briefing.weather_briefing.tactical_notes)
            if briefing.tidal_current_briefing is not None:
                llm_tactical_tidal = briefing.tidal_current_briefing.tactical_analysis
            if briefing.boat_setup_briefing is not None:
                llm_boat_setup_commentary = BoatSetupCommentaryDraft(
                    setup_headline=briefing.boat_setup_briefing.setup_headline,
                    dock_out_rig_plan=list(briefing.boat_setup_briefing.dock_out_rig_plan),
                    on_water_transition_plan=list(briefing.boat_setup_briefing.on_water_transition_plan),
                    sail_and_crew_setup=list(briefing.boat_setup_briefing.sail_and_crew_setup),
                )
            if briefing.race_telemetry is not None:
                llm_telemetry_commentary = RaceTelemetryCommentaryDraft(
                    headline_summary=briefing.race_telemetry.headline_summary,
                    execution_highlights=list(briefing.race_telemetry.execution_highlights),
                    coaching_observations=list(briefing.race_telemetry.coaching_observations),
                )
        else:
            draft = self._parse_structured_response(structured_response, RegattaBriefingSynthesis)
            briefing = draft.to_regatta_briefing()
            if draft.weather_commentary is not None:
                llm_weather_summary = draft.weather_commentary.headline_summary
                llm_weather_notes = list(draft.weather_commentary.tactical_notes)
            llm_tactical_tidal = draft.tidal_tactical_analysis
            llm_boat_setup_commentary = draft.boat_setup_commentary
            llm_telemetry_commentary = draft.telemetry_commentary

        # Deterministically enforce authoritative metadata & audit trails
        briefing.regatta_id = regatta.regatta_id
        briefing.provider = provider.provider_name
        briefing.event_url = provider.event_url(regatta)
        briefing.phase = request.phase
        briefing.generated_at = datetime.now().astimezone().isoformat()
        if request.target_date and not briefing.target_date:
            briefing.target_date = request.target_date
        if request.day_number is not None and briefing.day_number is None:
            briefing.day_number = request.day_number
        if request.total_race_days is not None and briefing.total_race_days is None:
            briefing.total_race_days = request.total_race_days
        if regatta.boat_class:
            briefing.boat_class_focus = regatta.boat_class
        if regatta.boat_name:
            briefing.boat_name_focus = regatta.boat_name
        if not allow_results:
            briefing.results_recap = []
            briefing.previous_day_summary = ""
            briefing.competitor_feedback = None
        if request.phase != "pre_regatta":
            briefing.fleet_summary = None
        if request.phase != "pre_day":
            briefing.previous_day_summary = ""
            briefing.strategic_considerations = None
        if request.phase == "end_of_day":
            briefing.course_info = None
            briefing.next_day_logistics = LogisticsChecklist(
                amendment_alerts=list(briefing.next_day_logistics.amendment_alerts)
            )
        if not regatta.boat_name:
            for div_summary in briefing.results_recap:
                div_summary.target_boat_day_impact = None
                for impact_note in div_summary.race_by_race_impact:
                    impact_note.target_boat_impact = None
        elif request.phase == "end_of_day":
            _backfill_end_of_day_race_impact(briefing, ctx._results_payload, regatta.boat_name)
        if request.phase == "end_of_day" and not regatta.boat_name:
            _backfill_end_of_day_race_impact(briefing, ctx._results_payload, None)
        _finalize_plan_execution_review(briefing, ctx._pre_race_plan_payload)

        # Deterministically stamp competitor feedback metadata & enforce causal + boat-only gating
        if (
            allow_results
            and has_boat_focus
            and ctx._feedback_payload is not None
            and ctx._feedback_payload.get("entries")
        ):
            if briefing.competitor_feedback is None:
                briefing.competitor_feedback = CompetitorFeedbackSection()
            briefing.competitor_feedback.scope = (
                "previous_days" if request.phase == "pre_day" else "race_day"
            )
            briefing.competitor_feedback.days_covered = list(
                ctx._feedback_payload.get("days_covered", [])
            )
            briefing.competitor_feedback.target_date = (
                request.target_date or ctx._feedback_payload.get("target_date")
            )
            briefing.competitor_feedback.submissions_count = int(
                ctx._feedback_payload.get("feedback_count", 0)
            )
            briefing.competitor_feedback.source_files = list(
                ctx._feedback_payload.get("source_files", [])
            )
        else:
            briefing.competitor_feedback = None

        # Deterministically attach extracted course diagram images so paths are never hallucinated
        if request.phase != "end_of_day" and ctx._course_diagrams:
            if briefing.course_info is None:
                briefing.course_info = CourseInfo(
                    course_area=briefing.regatta_summary.venue.racing_area,
                    diagram_images=list(ctx._course_diagrams),
                )
            else:
                briefing.course_info.diagram_images = list(ctx._course_diagrams)

        # Deterministically attach authoritative weather telemetry & alerts (preserving Gemini commentary)
        if ctx._weather_briefing is not None:
            merged_weather = ctx._weather_briefing.model_copy(deep=True)
            if llm_weather_summary:
                merged_weather.headline_summary = llm_weather_summary
            if llm_weather_notes:
                merged_weather.tactical_notes = llm_weather_notes
            briefing.weather_briefing = merged_weather
        else:
            briefing.weather_briefing = None

        # Deterministically attach daily aggregation regatta weather (pre_regatta ONLY)
        if request.phase == "pre_regatta" and ctx._daily_weather is not None:
            merged_daily = ctx._daily_weather.model_copy(deep=True)
            if briefing.weather_briefing is None:
                if llm_weather_summary:
                    merged_daily.headline_summary = llm_weather_summary
                if llm_weather_notes:
                    merged_daily.tactical_notes = llm_weather_notes
            briefing.daily_weather = merged_daily
        else:
            briefing.daily_weather = None

        # Deterministically attach authoritative NOAA tide/current telemetry (omitted on pre_regatta)
        if request.phase != "pre_regatta" and ctx._tidal_current_briefing is not None:
            merged_tidal = ctx._tidal_current_briefing.model_copy(deep=True)
            merged_tidal.tactical_analysis = llm_tactical_tidal
            briefing.tidal_current_briefing = merged_tidal
        else:
            briefing.tidal_current_briefing = None

        # Deterministically attach boat setup & tuning guide match (pre_day / pre_regatta only, preserving Gemini commentary)
        if request.phase in ("pre_day", "pre_regatta") and ctx._boat_setup_briefing is not None:
            merged_setup = ctx._boat_setup_briefing.model_copy(deep=True)
            if llm_boat_setup_commentary is not None:
                if llm_boat_setup_commentary.setup_headline:
                    merged_setup.setup_headline = llm_boat_setup_commentary.setup_headline
                if llm_boat_setup_commentary.dock_out_rig_plan:
                    merged_setup.dock_out_rig_plan = list(llm_boat_setup_commentary.dock_out_rig_plan)
                if llm_boat_setup_commentary.on_water_transition_plan:
                    merged_setup.on_water_transition_plan = list(
                        llm_boat_setup_commentary.on_water_transition_plan
                    )
                if llm_boat_setup_commentary.sail_and_crew_setup:
                    merged_setup.sail_and_crew_setup = list(llm_boat_setup_commentary.sail_and_crew_setup)
            briefing.boat_setup_briefing = merged_setup
        else:
            briefing.boat_setup_briefing = None

        # Deterministically attach Vakaros post-race telemetry (end_of_day boat briefings only, preserving Gemini commentary)
        if request.phase == "end_of_day" and ctx._race_telemetry_briefing is not None:
            merged_tel = ctx._race_telemetry_briefing.model_copy(deep=True)
            if llm_telemetry_commentary is not None:
                if llm_telemetry_commentary.headline_summary:
                    merged_tel.headline_summary = llm_telemetry_commentary.headline_summary
                if llm_telemetry_commentary.execution_highlights:
                    merged_tel.execution_highlights = list(llm_telemetry_commentary.execution_highlights)
                if llm_telemetry_commentary.coaching_observations:
                    merged_tel.coaching_observations = list(llm_telemetry_commentary.coaching_observations)
            briefing.race_telemetry = merged_tel
        else:
            briefing.race_telemetry = None

        for src in ctx.sources_used:
            if src not in briefing.sources_used:
                briefing.sources_used.append(src)
        for warn in ctx.warnings:
            if warn not in briefing.data_warnings:
                briefing.data_warnings.append(warn)

        return briefing

    @staticmethod
    def _parse_structured_response(response: Any, schema_cls: type) -> Any:
        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, schema_cls):
            return parsed
        if isinstance(parsed, dict):
            return schema_cls.model_validate(parsed)
        raw_text = (getattr(response, "text", None) or "").strip()
        if not raw_text:
            raise ValueError(f"Empty structured response from Gemini for {schema_cls.__name__}")
        return schema_cls.model_validate_json(raw_text)
