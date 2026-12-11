import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

# Allow running directly via `python src/morning_briefing.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agent.briefing_agent import MorningBriefingAgent
from src.agent.progress import ProgressReporter
from src.briefing.scheduler import (
    BriefingRequest,
    briefing_filename_stem,
    build_full_schedule,
    resolve_auto_briefing,
    resolve_explicit_request,
    validate_briefing_request,
)
from src.models.briefing import RaceDaySchedule, RegattaBriefing, RegattaScheduleExtraction
from src.models.regatta import RegattaInput, load_regattas_from_csv
from src.providers.registry import get_provider
from src.render.briefing_renderer import write_briefing_outputs, write_master_hub
from src.tools.boats import DEFAULT_BOATS_DIR, boat_folder_slug, normalize_alnum

console = Console()


def _parse_reference_datetime(date_str: str | None) -> datetime:
    now = datetime.now().astimezone()
    if not date_str:
        return now
    cleaned = date_str.strip()
    if "T" in cleaned:
        parsed = datetime.fromisoformat(cleaned)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=now.tzinfo)
    parsed_date = datetime.fromisoformat(f"{cleaned}T{now.hour:02d}:{now.minute:02d}:00")
    return parsed_date.replace(tzinfo=now.tzinfo)


def _print_briefing_summary(
    briefing: RegattaBriefing,
    paths: dict[str, Path],
    timing_summary: str,
) -> None:
    venue = briefing.regatta_summary.venue
    coords = (
        f"{venue.latitude:.5f}, {venue.longitude:.5f} ({venue.coordinate_source})"
        if venue.latitude is not None and venue.longitude is not None
        else "Unresolved"
    )
    table = Table(show_header=False, box=None, padding=(0, 1))
    table.add_column("Field", style="bold cyan", no_wrap=True)
    table.add_column("Value")
    table.add_row("Phase", briefing.phase)
    if briefing.boat_class_focus:
        table.add_row("Class Focus", briefing.boat_class_focus)
    if briefing.boat_name_focus:
        table.add_row("Boat Focus", briefing.boat_name_focus)
    table.add_row("Target Date", briefing.target_date or "Full Regatta")
    if briefing.day_number:
        day_str = f"Day {briefing.day_number}" + (
            f" of {briefing.total_race_days}" if briefing.total_race_days else ""
        )
        table.add_row("Race Day", day_str)
    table.add_row(
        "Regatta Dates",
        f"{briefing.regatta_summary.start_date or 'TBD'} to {briefing.regatta_summary.end_date or 'TBD'}",
    )
    table.add_row("Venue", venue.venue_name or "TBD")
    table.add_row("Coordinates", coords)
    if briefing.weather_briefing and briefing.weather_briefing.timeline:
        wb = briefing.weather_briefing
        weather_parts = [p for p in (wb.wind_range_kts, wb.dominant_wind_dir, wb.temp_range_f) if p]
        if wb.alerts:
            weather_parts.append(f"{len(wb.alerts)} alert(s)")
        table.add_row("Weather", " · ".join(weather_parts))
    if briefing.tidal_current_briefing:
        tb = briefing.tidal_current_briefing
        tide_parts = []
        if tb.tide_station:
            tide_parts.append(f"Tide {tb.tide_station.station_id} ({tb.tide_station.distance_nm:.1f} nm)")
        if tb.current_stations:
            mode_note = "tide-primary" if tb.tactical_weighting == "tide_primary_current_summary" else "local current"
            tide_parts.append(f"{len(tb.current_stations)} current stn(s) ({mode_note})")
        if tb.live_nowcast:
            tide_parts.append(f"PORTS {tb.live_nowcast.speed_kts:.2f} kt")
        if tide_parts:
            table.add_row("Tides & Currents", " · ".join(tide_parts))
    if briefing.competitor_feedback and briefing.competitor_feedback.submissions_count:
        cf = briefing.competitor_feedback
        fb_parts = [f"{cf.submissions_count} submission(s)"]
        if cf.days_covered:
            fb_parts.append("Day(s) " + ", ".join(str(d) for d in cf.days_covered))
        if cf.source_files:
            fb_parts.append(", ".join(cf.source_files))
        table.add_row("Competitor Feedback", " · ".join(fb_parts))
    if briefing.boat_setup_briefing:
        bs = briefing.boat_setup_briefing
        bs_parts = [bs.boat_name]
        if bs.tuning_guide_title:
            bs_parts.append(bs.tuning_guide_title)
        if bs.forecast_matched and bs.primary_band:
            bs_parts.append(f"Primary: {bs.primary_band.band_name}")
        elif not bs.forecast_matched:
            bs_parts.append("Base Reference")
        table.add_row("Boat Setup", " · ".join(bs_parts))
    if briefing.strategic_considerations:
        sc = briefing.strategic_considerations
        sc_parts: list[str] = []
        if sc.process_goals:
            sc_parts.append(f"{len(sc.process_goals)} process goal(s)")
        plan_legs: list[str] = []
        if sc.start_strategy:
            plan_legs.append(f"{len(sc.start_strategy)} start")
        if sc.beat_plan:
            plan_legs.append(f"{len(sc.beat_plan)} beat")
        if sc.run_plan:
            plan_legs.append(f"{len(sc.run_plan)} run")
        if plan_legs:
            sc_parts.append("race plan (" + ", ".join(plan_legs) + ")")
        elif sc.weather_strategy:
            sc_parts.append(f"{len(sc.weather_strategy)} weather call(s)")
        if sc.boats_to_watch:
            sc_parts.append(f"{len(sc.boats_to_watch)} boat(s) to watch")
        if sc_parts:
            table.add_row("Strategic Brief", " · ".join(sc_parts))
    if briefing.plan_execution_review:
        rev = briefing.plan_execution_review
        rev_parts: list[str] = []
        if rev.process_goal_checks:
            counts: dict[str, int] = {}
            for chk in rev.process_goal_checks:
                counts[chk.status] = counts.get(chk.status, 0) + 1
            status_bits = [
                f"{counts[st]} {st}"
                for st in ("achieved", "partial", "missed", "unobserved")
                if counts.get(st)
            ]
            if status_bits:
                rev_parts.append(", ".join(status_bits))
        if rev.carry_forward_focus:
            rev_parts.append(f"{len(rev.carry_forward_focus)} carry-forward")
        if rev.source_pre_day_file:
            rev_parts.append(f"vs. {rev.source_pre_day_file}")
        if rev_parts:
            table.add_row("Plan Review", " · ".join(rev_parts))
    if briefing.race_telemetry:
        rt = briefing.race_telemetry
        rt_parts = [
            f"{len(rt.races)} race(s)",
            f"{rt.racing_distance_nm:.2f} nm",
            f"avg {rt.overall_avg_sog_kts:.2f} / peak {rt.overall_max_sog_kts:.1f} kt",
        ]
        if rt.sidecar_used:
            rt_parts.append("sidecar overrides")
        table.add_row("Race Telemetry", " · ".join(rt_parts))
    table.add_row("HTML Report", str(paths["html"]))
    if "telemetry_html" in paths:
        table.add_row("Telemetry Details", str(paths["telemetry_html"]))
    if "race_plan_html" in paths:
        table.add_row("Written Race Plan", str(paths["race_plan_html"]))
    if "forecast_timeline_html" in paths:
        table.add_row("Forecast Timeline", str(paths["forecast_timeline_html"]))
    if "tides_currents_html" in paths:
        table.add_row("Tides & Currents", str(paths["tides_currents_html"]))
    if "courses_html" in paths:
        table.add_row("Courses Page (P2)", str(paths["courses_html"]))
    if "quick_tune_html" in paths:
        table.add_row("Quick-Tune Page", str(paths["quick_tune_html"]))
    if "tuning_patterns_html" in paths:
        table.add_row("Pattern Adjustments", str(paths["tuning_patterns_html"]))
    table.add_row("Markdown", str(paths["md"]))
    table.add_row("JSON", str(paths["json"]))
    if "boat_hub" in paths:
        table.add_row("Boat Hub", str(paths["boat_hub"]))
    table.add_row("Regatta Hub", str(paths["hub"]))
    table.add_row("Timing", timing_summary)

    console.print(Panel(table, title=f"[bold]{briefing.headline}[/bold]", border_style="cyan"))


def run_for_regatta(
    regatta: RegattaInput,
    output_root: Path,
    phase: str,
    agent: MorningBriefingAgent,
    target_date: str | None = None,
    day_number: int | None = None,
    as_of: datetime | None = None,
    refresh: bool = False,
    dry_run_schedule: bool = False,
    verbose: bool = False,
    quiet: bool = False,
    telemetry_file: Path | None = None,
) -> list[dict[str, Path]]:
    """Resolve schedule & generate requested briefing(s) for a single regatta."""
    provider = get_provider(regatta.provider)
    regatta_dir = output_root / regatta.slug
    briefings_dir = regatta_dir / "briefings"
    progress = ProgressReporter(console=console, quiet=quiet, verbose=verbose)

    if not quiet:
        boat_label = f" · [green]{regatta.boat_name}[/green]" if regatta.boat_name else ""
        console.print(
            f"\n[bold blue]Regatta:[/bold blue] {regatta.name} "
            f"([cyan]{regatta.provider}#{regatta.regatta_id}[/cyan]){boat_label}"
        )

    race_days: list[RaceDaySchedule] = []
    schedule_cache = regatta_dir / "schedule.json"
    cached_race_days: list[RaceDaySchedule] = []
    if schedule_cache.exists():
        try:
            cached_schedule = RegattaScheduleExtraction.model_validate(
                json.loads(schedule_cache.read_text(encoding="utf-8"))
            )
            cached_race_days = cached_schedule.race_days
        except Exception:
            cached_race_days = []

    needs_schedule = (
        phase in ("auto", "all")
        or (day_number is not None and not target_date)
        or (phase in ("pre_day", "end_of_day") and not cached_race_days)
    )
    if needs_schedule:
        progress.info("Resolving multi-day racing schedule from official documents...")
        schedule = agent.extract_schedule(
            regatta, provider, regatta_dir, refresh=refresh, progress=progress
        )
        race_days = schedule.race_days
        progress.info(f"Found {len(race_days)} scheduled race day(s).")
    else:
        race_days = cached_race_days

    requests: list[BriefingRequest]
    if phase == "auto":
        ref_dt = as_of or _parse_reference_datetime(target_date)
        requests = [resolve_auto_briefing(race_days, as_of=ref_dt)]
    elif phase == "all":
        requests = build_full_schedule(race_days)
    else:
        explicit_req = resolve_explicit_request(
            phase=phase,  # type: ignore[arg-type]
            race_days=race_days,
            target_date=target_date,
            day_number=day_number,
        )
        skip_reason = validate_briefing_request(explicit_req, race_days, as_of=as_of)
        if skip_reason:
            if not quiet:
                console.print(f"[yellow]Skipping {regatta.name}:[/yellow] {skip_reason}")
            return []
        requests = [explicit_req]

    if dry_run_schedule:
        sched_table = Table(title=f"Planned Briefings — {regatta.name}")
        sched_table.add_column("Filename Stem")
        sched_table.add_column("Phase")
        sched_table.add_column("Day")
        sched_table.add_column("Target Date")
        sched_table.add_column("Reason")
        for req in requests:
            sched_table.add_row(
                briefing_filename_stem(req),
                req.phase,
                str(req.day_number or "-"),
                req.target_date or "-",
                req.reason,
            )
        console.print(sched_table)
        return []

    generated_paths: list[dict[str, Path]] = []
    boat_slug = boat_folder_slug(regatta.boat_name) if regatta.boat_name else None
    total_reqs = len(requests)
    for idx, req in enumerate(requests):
        stem = briefing_filename_stem(req)
        briefing_progress = ProgressReporter(console=console, quiet=quiet, verbose=verbose)
        briefing_progress.info(
            f"[{idx + 1}/{total_reqs}] Generating [bold]{req.phase}[/bold] briefing (`{stem}`) — {req.reason}"
        )
        # Only force website refresh on the first briefing in a batch
        briefing = agent.generate_briefing(
            regatta=regatta,
            provider=provider,
            regatta_dir=regatta_dir,
            request=req,
            refresh=(refresh and idx == 0),
            progress=briefing_progress,
            race_days=race_days,
            as_of=as_of,
            telemetry_file=telemetry_file,
        )
        t_render = time.monotonic()
        paths = write_briefing_outputs(briefing, briefings_dir, stem=stem, boat_slug=boat_slug)
        briefing_progress.record_timing("render", time.monotonic() - t_render)
        timing_summary = briefing_progress.format_timing_summary()
        briefing_progress.info(f"[green]{timing_summary}[/green]")
        if not quiet:
            _print_briefing_summary(briefing, paths, timing_summary)
        generated_paths.append(paths)

    return generated_paths


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Generate Gemini-powered Morning, Pre-Regatta, and End-of-Day Sailing Briefings "
            "(JSON, Markdown, and standalone HTML) from regattas.csv."
        )
    )
    parser.add_argument(
        "--input",
        default=Path("regattas.csv"),
        type=Path,
        help="Path to input CSV file (default: regattas.csv).",
    )
    parser.add_argument(
        "--output-dir",
        default=Path("regattas"),
        type=Path,
        help="Root output directory for regatta folders and HTML hub (default: regattas).",
    )
    parser.add_argument(
        "--boats-dir",
        default=DEFAULT_BOATS_DIR,
        type=Path,
        help="Root directory containing per-boat configurations and tuning guide cache (default: boats).",
    )
    parser.add_argument(
        "--regatta-id",
        default=None,
        help="Optional regatta_id filter to process only one entry from the CSV.",
    )
    parser.add_argument(
        "--phase",
        choices=["auto", "pre_regatta", "pre_day", "end_of_day", "all"],
        default="auto",
        help=(
            "Briefing lifecycle phase: 'auto' chooses based on date/time, 'all' generates "
            "pre_regatta + pre_day & end_of_day for every race day (default: auto)."
        ),
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Optional ISO date (YYYY-MM-DD) or ISO datetime for target race day / auto reference.",
    )
    parser.add_argument(
        "--day",
        type=int,
        default=None,
        help="Optional 1-based race day number (e.g., --day 2).",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help=(
            "Optional ISO datetime or date (e.g., '2026-11-22T10:15:00-05:00') simulating current time "
            "for auto phase selection, 48-hour weather horizon, cached weather TTL, and live PORTS lookup."
        ),
    )
    parser.add_argument(
        "--boat-class",
        default=None,
        help="Optional class/division focus override (e.g., 'J/105').",
    )
    parser.add_argument(
        "--boat-name",
        default=None,
        help="Optional boat name highlight override (e.g., 'Patriot').",
    )
    parser.add_argument(
        "--telemetry-file",
        default=None,
        type=Path,
        help="Optional explicit Vakaros CSV telemetry file path for end_of_day briefings (otherwise auto-discovered in regattas/<slug>/telemetry/<boat_slug>/).",
    )
    parser.add_argument(
        "--shared-only",
        action="store_true",
        help="Process only generic (boat-agnostic) CSV rows where boat_name is blank (cannot be combined with --boat-name).",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Re-scrape event documents/overview and re-parse saved HTML results instead of using cache.",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Gemini model name (default: GEMINI_MODEL env var or gemini-3.6-flash).",
    )
    parser.add_argument(
        "--dry-run-schedule",
        action="store_true",
        help="Resolve and print the planned briefing schedule without generating full briefings.",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show extra per-step diagnostic details (tool args, per-model timings).",
    )
    verbosity.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress live progress output and print only final paths.",
    )
    return parser


def select_regattas_for_run(
    regattas: list[RegattaInput],
    *,
    regatta_id: str | None = None,
    boat_class: str | None = None,
    boat_name: str | None = None,
    shared_only: bool = False,
) -> list[RegattaInput]:
    """Filter/override regatta CSV rows for a CLI run, supporting multiple boats in one regatta.

    - Filters by `regatta_id` when supplied.
    - When `shared_only` is True, filters strictly to generic rows where `boat_name` is blank.
    - When `boat_name` is supplied and matches existing row(s) in `regattas.csv`, filters to
      those matching row(s) instead of overwriting other boats' rows.
    - When `boat_name` does not match any row in `regattas.csv` (e.g., blank CSV column or
      ad-hoc override), applies it as an override and deduplicates by `(regatta_id, boat_class, boat_name)`.
    """
    filtered = list(regattas)
    if regatta_id:
        rid = regatta_id.strip()
        filtered = [r for r in filtered if r.regatta_id == rid]
        if not filtered:
            return []

    if shared_only:
        filtered = [r for r in filtered if not (r.boat_name or "").strip()]
        if not filtered:
            return []

    matched_existing_boat = False
    if boat_name:
        norm_boat = normalize_alnum(boat_name)
        norm_cls = normalize_alnum(boat_class) if boat_class else ""
        matching_rows = [
            r
            for r in filtered
            if r.boat_name
            and normalize_alnum(r.boat_name) == norm_boat
            and (not norm_cls or not r.boat_class or normalize_alnum(r.boat_class) == norm_cls)
        ]
        if matching_rows:
            filtered = matching_rows
            matched_existing_boat = True

    updated: list[RegattaInput] = []
    seen_keys: set[tuple[str, str, str]] = set()
    for r in filtered:
        data = r.model_dump(exclude={"slug"})
        if boat_class:
            data["boat_class"] = boat_class
        if boat_name and not matched_existing_boat:
            data["boat_name"] = boat_name
        item = RegattaInput(**data)
        key = (
            item.regatta_id,
            normalize_alnum(item.boat_class or ""),
            normalize_alnum(item.boat_name or ""),
        )
        if key not in seen_keys:
            seen_keys.add(key)
            updated.append(item)
    return updated


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.shared_only and args.boat_name:
        console.print("[red]--shared-only cannot be combined with --boat-name.[/red]")
        return 1
    if args.telemetry_file and args.shared_only:
        console.print("[red]--telemetry-file cannot be combined with --shared-only (telemetry is strictly per-boat).[/red]")
        return 1

    regattas = load_regattas_from_csv(args.input)
    updated_regattas = select_regattas_for_run(
        regattas,
        regatta_id=args.regatta_id,
        boat_class=args.boat_class,
        boat_name=args.boat_name,
        shared_only=args.shared_only,
    )
    if not updated_regattas:
        console.print(
            f"[red]No matching regatta found in {args.input}"
            + (f" for regatta_id='{args.regatta_id}'" if args.regatta_id else "")
            + ".[/red]"
        )
        return 1

    if args.telemetry_file:
        distinct_boats = {normalize_alnum(r.boat_name or "") for r in updated_regattas}
        if not args.boat_name or "" in distinct_boats or len(distinct_boats) != 1:
            console.print(
                "[red]--telemetry-file requires --boat-name targeting a single boat so one boat's "
                "telemetry can never be attached to another boat or a shared briefing.[/red]"
            )
            return 1

    agent = MorningBriefingAgent(model=args.model, boats_dir=args.boats_dir)
    as_of_dt = _parse_reference_datetime(args.as_of) if args.as_of else None

    total_generated = 0
    refreshed_regatta_slugs: set[str] = set()
    for regatta in updated_regattas:
        # When multiple boats share the same regatta, only force a live refresh on the first boat
        # so subsequent boats reuse the freshly downloaded NOR/SI/results/weather cache.
        refresh_this_regatta = bool(args.refresh and regatta.slug not in refreshed_regatta_slugs)
        if refresh_this_regatta:
            refreshed_regatta_slugs.add(regatta.slug)
        paths_list = run_for_regatta(
            regatta=regatta,
            output_root=args.output_dir,
            phase=args.phase,
            agent=agent,
            target_date=args.date,
            day_number=args.day,
            as_of=as_of_dt,
            refresh=refresh_this_regatta,
            dry_run_schedule=args.dry_run_schedule,
            verbose=args.verbose,
            quiet=args.quiet,
            telemetry_file=args.telemetry_file,
        )
        total_generated += len(paths_list)

    if total_generated > 0:
        master_hub = write_master_hub(args.output_dir)
        console.print(f"\n[bold green]Done![/bold green] Generated {total_generated} briefing(s).")
        console.print(f"Master HTML Hub: [underline]{master_hub.resolve()}[/underline]")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
