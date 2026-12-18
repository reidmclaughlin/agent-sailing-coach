import argparse
import csv
import os
import re
import shutil
import stat
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

# Allow running directly via `python src/manage_boats.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.models.boat import BoatConfig, HostingConfig, TuningGuideConfig
from src.models.briefing import WeatherBriefing, WeatherTimelineStep
from src.models.regatta import RegattaInput, load_regattas_from_csv, sanitize_filename
from src.tools.boats import (
    BOAT_CONFIG_FILENAME,
    DEFAULT_BOATS_DIR,
    boat_folder_slug,
    discover_boat_configs,
    resolve_boat_config,
    resolve_tuning_guide_pdf_path,
)
from src.tools.tuning import (
    compute_file_sha256,
    extract_tuning_guide_profile,
    match_tuning_guide_to_forecast,
    tuning_cache_dir,
)

_COMPASS_16 = (
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
)


def _degrees_to_cardinal(degrees: float) -> str:
    return _COMPASS_16[int(((float(degrees) % 360.0) + 11.25) // 22.5) % 16]

console = Console()


def _cache_status(pdf_path: Path | None, boats_dir: Path) -> str:
    if pdf_path is None or not pdf_path.exists():
        return "[red]PDF missing[/red]"
    sha = compute_file_sha256(pdf_path)
    stem = f"{sanitize_filename(pdf_path.stem)}_{sha[:12]}"
    cdir = tuning_cache_dir(boats_dir)
    md_ok = (cdir / f"{stem}.md").exists()
    json_ok = (cdir / f"{stem}.json").exists()
    if md_ok and json_ok:
        return "[green]Cached (MD + JSON)[/green]"
    if md_ok:
        return "[yellow]MD only (JSON pending)[/yellow]"
    return "[yellow]Not yet ingested[/yellow]"


def cmd_list(args: argparse.Namespace) -> int:
    boats_dir: Path = args.boats_dir
    configs, warnings = discover_boat_configs(boats_dir)
    for w in warnings:
        console.print(f"[yellow]Warning:[/yellow] {w}")

    if not configs:
        console.print(f"No boats configured under [cyan]{boats_dir}[/cyan].")
        return 0

    table = Table(title=f"Configured Boats ({boats_dir})")
    table.add_column("Boat Name", style="bold cyan")
    table.add_column("Class")
    table.add_column("Hull Variant")
    table.add_column("Sail Selection")
    table.add_column("Tuning Guide PDF")
    table.add_column("Cache Status")

    for cfg_path, cfg in configs:
        tg = cfg.tuning_guide
        pdf_path = resolve_tuning_guide_pdf_path(cfg, cfg_path, PROJECT_ROOT)
        table.add_row(
            cfg.boat_name,
            cfg.boat_class,
            (tg.hull_variant if tg else "") or cfg.hull_construction or "All",
            tg.sail_selection_mode if tg else "—",
            tg.pdf_path if tg else "—",
            _cache_status(pdf_path, boats_dir) if tg else "—",
        )

    console.print(table)
    return 0


def _default_cf_project_name(boat_slug: str) -> str:
    safe = re.sub(r"[^a-z0-9-]+", "-", boat_slug.lower().replace("_", "-")).strip("-")
    return f"{safe or 'boat'}-briefings"


def _write_deploy_script(
    scripts_dir: Path,
    boat_slug: str,
    boat_name: str,
    production_url: str = "",
    *,
    force: bool = False,
) -> tuple[Path, bool]:
    """Create executable scripts/deploy_<boat_slug>.sh for one-command Cloudflare Pages deploy."""
    scripts_dir.mkdir(parents=True, exist_ok=True)
    script_path = scripts_dir / f"deploy_{boat_slug}.sh"
    if script_path.exists() and not force:
        return script_path, False

    url_comment = f"# Stable production URL: {production_url}\n" if production_url else ""
    safe_name = boat_name.replace('"', '\\"')
    content = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n\n"
        f"# Export and deploy {boat_name}'s isolated static briefings to Cloudflare Pages.\n"
        f"{url_comment}"
        'REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"\n'
        'cd "$REPO_ROOT"\n\n'
        "exec .venv/bin/python src/export_boat_site.py \\\n"
        f'  --boat-name "{safe_name}" \\\n'
        "  --deploy \\\n"
        '  "$@"\n'
    )
    script_path.write_text(content, encoding="utf-8")
    current_mode = script_path.stat().st_mode
    script_path.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script_path, True


def _append_boat_row_to_csv(csv_path: Path, regatta: RegattaInput) -> bool:
    """Append a boat's regatta row to regattas.csv if an identical (regatta_id, boat_name) row isn't present."""
    fieldnames = ["regatta_id", "name", "provider", "url", "boat_class", "boat_name"]
    existing_rows: list[dict[str, str]] = []
    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row:
                    existing_rows.append({k: (v or "").strip() for k, v in row.items() if k})

    target_id = regatta.regatta_id.strip()
    target_boat = (regatta.boat_name or "").strip().lower()
    for row in existing_rows:
        if row.get("regatta_id", "").strip() == target_id and row.get("boat_name", "").strip().lower() == target_boat:
            return False

    existing_rows.append(
        {
            "regatta_id": target_id,
            "name": regatta.name,
            "provider": regatta.provider or "manual",
            "url": regatta.url or "",
            "boat_class": regatta.boat_class or "",
            "boat_name": regatta.boat_name or "",
        }
    )
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in existing_rows:
            writer.writerow({k: row.get(k, "") for k in fieldnames})
    return True


def _enroll_boat_in_regatta(
    *,
    cfg: BoatConfig,
    boat_slug: str,
    regatta_id: str,
    csv_path: Path,
    output_dir: Path,
    regatta_name: str = "",
    regatta_url: str = "",
    provider: str = "manual",
    templates_dir: Path | None = None,
) -> dict[str, str]:
    """Enroll a configured boat in a regatta: update regattas.csv and scaffold per-boat tracking folders."""
    existing_regattas = load_regattas_from_csv(csv_path) if csv_path.exists() else []
    base_match = next((r for r in existing_regattas if r.regatta_id == regatta_id.strip()), None)

    eff_name = regatta_name.strip() or (base_match.name if base_match else "")
    if not eff_name:
        raise ValueError(
            f"Regatta '{regatta_id}' was not found in {csv_path}. "
            "Pass --regatta-name (or initialize the regatta first with src/manage_manual_regatta.py init --add-to-csv)."
        )
    eff_provider = (base_match.provider if base_match else provider) or "manual"
    eff_url = regatta_url.strip() or (base_match.url if base_match and base_match.url else "")

    regatta = RegattaInput(
        regatta_id=regatta_id.strip(),
        name=eff_name,
        provider=eff_provider,
        url=eff_url or None,
        boat_class=cfg.boat_class,
        boat_name=cfg.boat_name,
    )

    csv_added = _append_boat_row_to_csv(csv_path, regatta)
    regatta_dir = output_dir / regatta.slug
    feedback_dir = regatta_dir / "feedback" / boat_slug
    telemetry_dir = regatta_dir / "telemetry" / boat_slug
    briefings_dir = regatta_dir / "briefings" / boat_slug

    feedback_dir.mkdir(parents=True, exist_ok=True)
    telemetry_dir.mkdir(parents=True, exist_ok=True)
    briefings_dir.mkdir(parents=True, exist_ok=True)

    # Copy feedback template into the boat's feedback folder for quick race-day notes
    src_template = (templates_dir or (PROJECT_ROOT / "templates")) / "feedback_template.md"
    dst_template = feedback_dir / "_feedback_template.md"
    template_copied = False
    if src_template.exists() and not dst_template.exists():
        shutil.copy2(src_template, dst_template)
        template_copied = True

    return {
        "regatta_id": regatta.regatta_id,
        "regatta_name": regatta.name,
        "regatta_slug": regatta.slug,
        "regatta_dir": str(regatta_dir),
        "feedback_dir": str(feedback_dir),
        "telemetry_dir": str(telemetry_dir),
        "briefings_dir": str(briefings_dir),
        "feedback_template": str(dst_template) if (template_copied or dst_template.exists()) else "",
        "csv_status": f"Added row to {csv_path}" if csv_added else f"Row already exists in {csv_path}",
    }


def cmd_init(args: argparse.Namespace) -> int:
    boats_dir: Path = args.boats_dir
    slug = args.slug or boat_folder_slug(
        args.boat_name,
        args.boat_class,
        include_class=args.include_class_in_slug,
    )
    target_dir = boats_dir / slug
    config_path = target_dir / BOAT_CONFIG_FILENAME
    if config_path.exists() and not args.force:
        console.print(
            f"[red]Boat config already exists at {config_path}.[/red] Pass --force to overwrite."
        )
        return 1

    tg_cfg = (
        TuningGuideConfig(
            pdf_path=args.tuning_pdf,
            sailmaker=args.sailmaker or "",
            hull_variant=args.hull_variant or "",
            sail_selection_mode=args.sail_selection_mode,
            rig_gauge=args.rig_gauge or "",
            custom_notes=args.custom_notes or "",
        )
        if args.tuning_pdf
        else None
    )

    hosting_cfg: HostingConfig | None = None
    if args.cf_project or args.production_url or args.create_deploy_script:
        project_name = (args.cf_project or "").strip() or _default_cf_project_name(slug)
        branch = (args.cf_branch or "main").strip() or "main"
        prod_url = (args.production_url or "").strip() or f"https://{project_name}.pages.dev"
        hosting_cfg = HostingConfig(
            provider="cloudflare_pages",
            project_name=project_name,
            branch=branch,
            production_url=prod_url,
        )

    cfg = BoatConfig(
        boat_name=args.boat_name,
        boat_class=args.boat_class,
        sail_number=args.sail_number or "",
        hull_construction=args.hull_construction or "",
        tuning_guide=tg_cfg,
        hosting=hosting_cfg,
        sail_inventory=args.sail_inventory or [],
        notes=args.notes or "",
    )

    target_dir.mkdir(parents=True, exist_ok=True)
    config_path.write_text(cfg.model_dump_json(indent=2) + "\n", encoding="utf-8")
    console.print(f"[green]Created boat configuration:[/green] {config_path}")

    deploy_script_path: Path | None = None
    if args.create_deploy_script and hosting_cfg is not None:
        deploy_script_path, created = _write_deploy_script(
            args.scripts_dir,
            slug,
            cfg.boat_name,
            hosting_cfg.production_url,
            force=args.force,
        )
        verb = "Created" if created else "Kept existing"
        console.print(f"[green]{verb} deploy script:[/green] {deploy_script_path}")

    if args.ingest and tg_cfg is not None:
        pdf_path = resolve_tuning_guide_pdf_path(cfg, config_path, PROJECT_ROOT)
        if pdf_path is None:
            console.print(f"[red]Tuning guide PDF not found:[/red] {tg_cfg.pdf_path}")
            return 1
        _ingest_single_pdf(
            pdf_path,
            boats_dir,
            boat_class_hint=cfg.boat_class,
            sailmaker_hint=tg_cfg.sailmaker,
            model=args.model,
            refresh=True,
        )

    enroll_info: dict[str, str] | None = None
    if args.regatta_id:
        try:
            enroll_info = _enroll_boat_in_regatta(
                cfg=cfg,
                boat_slug=slug,
                regatta_id=args.regatta_id,
                csv_path=args.input,
                output_dir=args.output_dir,
                regatta_name=args.regatta_name or "",
                regatta_url=args.regatta_url or "",
            )
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")
            return 1

    summary = Table(show_header=False, box=None, padding=(0, 1))
    summary.add_column("Field", style="bold cyan", no_wrap=True)
    summary.add_column("Value")
    summary.add_row("Boat", f"{cfg.boat_name} ({cfg.boat_class})" + (f" · {cfg.sail_number}" if cfg.sail_number else ""))
    summary.add_row("Config", str(config_path))
    if hosting_cfg:
        summary.add_row("Hosting", f"{hosting_cfg.project_name} ({hosting_cfg.branch}) → {hosting_cfg.production_url}")
    if deploy_script_path:
        summary.add_row("Deploy Script", str(deploy_script_path))
    if enroll_info:
        summary.add_row("Regatta", f"{enroll_info['regatta_name']} ({enroll_info['regatta_id']})")
        summary.add_row("CSV", enroll_info["csv_status"])
        summary.add_row("Feedback Folder", enroll_info["feedback_dir"])
        summary.add_row("Telemetry Folder", enroll_info["telemetry_dir"])
        summary.add_row("Briefings Folder", enroll_info["briefings_dir"])
    console.print(Panel(summary, title="[bold green]Boat Setup Complete[/bold green]", border_style="green"))

    if enroll_info:
        console.print(
            "\nNext steps:\n"
            f"  1. Generate pre-regatta briefing:\n"
            f"     [bold].venv/bin/python src/morning_briefing.py --input {args.input} "
            f"--regatta-id {enroll_info['regatta_id']} --boat-name \"{cfg.boat_name}\" --phase pre_regatta[/bold]\n"
            f"  2. Drop post-race debrief notes in: [cyan]{enroll_info['feedback_dir']}[/cyan]\n"
            f"  3. Drop Vakaros Atlas CSV logs in:  [cyan]{enroll_info['telemetry_dir']}[/cyan]"
        )
    return 0


def cmd_enroll(args: argparse.Namespace) -> int:
    boats_dir: Path = args.boats_dir
    cfg, cfg_path, warnings = resolve_boat_config(
        args.boat_name,
        args.boat_class,
        boats_dir=boats_dir,
    )
    for w in warnings:
        console.print(f"[yellow]Warning:[/yellow] {w}")
    if cfg is None or cfg_path is None:
        console.print(
            f"[red]No configured boat found matching '{args.boat_name}'.[/red] "
            "Create it first with `src/manage_boats.py init --boat-name ... --boat-class ...`."
        )
        return 1

    slug = cfg_path.parent.name
    try:
        enroll_info = _enroll_boat_in_regatta(
            cfg=cfg,
            boat_slug=slug,
            regatta_id=args.regatta_id,
            csv_path=args.input,
            output_dir=args.output_dir,
            regatta_name=args.regatta_name or "",
            regatta_url=args.regatta_url or "",
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return 1

    deploy_script_path: Path | None = None
    if args.create_deploy_script:
        prod_url = cfg.hosting.production_url if cfg.hosting else ""
        deploy_script_path, _ = _write_deploy_script(
            args.scripts_dir,
            slug,
            cfg.boat_name,
            prod_url,
            force=args.force,
        )

    summary = Table(show_header=False, box=None, padding=(0, 1))
    summary.add_column("Field", style="bold cyan", no_wrap=True)
    summary.add_column("Value")
    summary.add_row("Boat", f"{cfg.boat_name} ({cfg.boat_class})")
    summary.add_row("Boat Config", str(cfg_path))
    summary.add_row("Regatta", f"{enroll_info['regatta_name']} ({enroll_info['regatta_id']})")
    summary.add_row("CSV", enroll_info["csv_status"])
    summary.add_row("Feedback Folder", enroll_info["feedback_dir"])
    summary.add_row("Telemetry Folder", enroll_info["telemetry_dir"])
    summary.add_row("Briefings Folder", enroll_info["briefings_dir"])
    if deploy_script_path:
        summary.add_row("Deploy Script", str(deploy_script_path))
    console.print(Panel(summary, title="[bold green]Boat Enrolled in Regatta[/bold green]", border_style="green"))
    return 0


def _ingest_single_pdf(
    pdf_path: Path,
    boats_dir: Path,
    *,
    boat_class_hint: str = "",
    sailmaker_hint: str = "",
    model: str | None = None,
    refresh: bool = False,
) -> None:
    cdir = tuning_cache_dir(boats_dir)
    console.print(f"Ingesting tuning guide PDF: [cyan]{pdf_path}[/cyan] ...")
    profile, json_path, md_path, cache_hit, warnings = extract_tuning_guide_profile(
        pdf_path,
        cdir,
        boat_class_hint=boat_class_hint,
        sailmaker_hint=sailmaker_hint,
        model=model,
        refresh=refresh,
    )
    for w in warnings:
        console.print(f"[yellow]Warning:[/yellow] {w}")

    status = "reused cache" if cache_hit else "extracted fresh"
    summary = Table(show_header=False, box=None, padding=(0, 1))
    summary.add_column("Field", style="bold cyan", no_wrap=True)
    summary.add_column("Value")
    summary.add_row("Title", profile.title)
    summary.add_row("Class / Sailmaker", f"{profile.boat_class or '?'} · {profile.sailmaker or '?'}")
    summary.add_row("Rig Gauge", profile.rig_gauge_type or "Unspecified")
    summary.add_row("Hull Variants", ", ".join(profile.available_hull_variants) or "All / Single")
    summary.add_row("Sail Suites", ", ".join(profile.available_sail_suites) or "All / Single")
    summary.add_row("Sail Selection Rules", str(len(profile.sail_selection_rules)))
    summary.add_row("Wind Bands", str(len(profile.wind_profiles)))
    summary.add_row("Condition Patterns", str(len(profile.condition_patterns)))
    summary.add_row("Cached Markdown", str(md_path))
    summary.add_row("Cached JSON", str(json_path))
    console.print(Panel(summary, title=f"[green]Tuning Guide Ready ({status})[/green]", border_style="green"))

    if profile.wind_profiles:
        bt = Table(title="Extracted Wind Condition Bands")
        bt.add_column("Band")
        bt.add_column("Wind (kt)")
        bt.add_column("Hull Variant")
        bt.add_column("Sail Suite")
        bt.add_column("Key Rig Settings")
        for b in profile.wind_profiles:
            w_range = (
                f"{b.wind_min_kts:g}–{b.wind_max_kts:g}"
                if b.wind_max_kts is not None
                else f"{b.wind_min_kts:g}+"
            )
            rig_txt = "; ".join(f"{r.control}: {r.setting}" for r in b.rig_settings[:4]) or "—"
            bt.add_row(b.band_name, w_range, b.hull_variant, b.sail_suite, rig_txt)
        console.print(bt)


def cmd_ingest(args: argparse.Namespace) -> int:
    boats_dir: Path = args.boats_dir
    if args.pdf:
        pdf_path = Path(args.pdf)
        if not pdf_path.exists():
            pdf_path = PROJECT_ROOT / args.pdf
        if not pdf_path.exists():
            console.print(f"[red]PDF not found:[/red] {args.pdf}")
            return 1
        _ingest_single_pdf(
            pdf_path.resolve(),
            boats_dir,
            boat_class_hint=args.boat_class or "",
            sailmaker_hint=args.sailmaker or "",
            model=args.model,
            refresh=args.refresh,
        )
        return 0

    if args.boat_name:
        cfg, cfg_path, warnings = resolve_boat_config(
            args.boat_name, args.boat_class, boats_dir=boats_dir
        )
        for w in warnings:
            console.print(f"[yellow]Warning:[/yellow] {w}")
        if cfg is None or cfg.tuning_guide is None:
            console.print("[red]No tuning guide configured for requested boat.[/red]")
            return 1
        pdf_path = resolve_tuning_guide_pdf_path(cfg, cfg_path, PROJECT_ROOT)
        if pdf_path is None:
            console.print(f"[red]Tuning guide PDF not found:[/red] {cfg.tuning_guide.pdf_path}")
            return 1
        _ingest_single_pdf(
            pdf_path,
            boats_dir,
            boat_class_hint=cfg.boat_class,
            sailmaker_hint=cfg.tuning_guide.sailmaker,
            model=args.model,
            refresh=args.refresh,
        )
        return 0

    # Ingest all configured boats
    configs, warnings = discover_boat_configs(boats_dir)
    for w in warnings:
        console.print(f"[yellow]Warning:[/yellow] {w}")
    if not configs:
        console.print(f"No boats found under [cyan]{boats_dir}[/cyan].")
        return 0

    seen_pdfs: set[Path] = set()
    for cfg_path, cfg in configs:
        if cfg.tuning_guide is None:
            continue
        pdf_path = resolve_tuning_guide_pdf_path(cfg, cfg_path, PROJECT_ROOT)
        if pdf_path is None:
            console.print(
                f"[yellow]Warning:[/yellow] Missing PDF '{cfg.tuning_guide.pdf_path}' for {cfg.boat_name}."
            )
            continue
        if pdf_path in seen_pdfs:
            continue
        seen_pdfs.add(pdf_path)
        _ingest_single_pdf(
            pdf_path,
            boats_dir,
            boat_class_hint=cfg.boat_class,
            sailmaker_hint=cfg.tuning_guide.sailmaker,
            model=args.model,
            refresh=args.refresh,
        )
    return 0


def _build_synthetic_weather(
    wind_start: float,
    wind_end: float,
    gust_max: float | None,
    dir_start: int,
    dir_end: int,
    steps_count: int = 9,
) -> WeatherBriefing:
    tz = ZoneInfo("America/New_York")
    base_dt = datetime(2026, 11, 29, 11, 0, tzinfo=tz)
    timeline: list[WeatherTimelineStep] = []
    for idx in range(steps_count):
        frac = idx / max(1, steps_count - 1)
        spd = round(wind_start + (wind_end - wind_start) * frac, 1)
        deg = int(round(dir_start + (dir_end - dir_start) * frac)) % 360
        gust = None
        if gust_max is not None:
            gust = round(max(spd, spd + (gust_max - max(wind_start, wind_end)) + 2.0 * frac), 1)
            gust = min(gust_max, gust) if idx < steps_count - 1 else gust_max
        dt = base_dt + timedelta(minutes=30 * idx)
        timeline.append(
            WeatherTimelineStep(
                timestamp=dt.isoformat(),
                local_time_label=dt.strftime("%H:%M %Z"),
                wind_speed_kts=spd,
                wind_gust_kts=gust,
                wind_deg=deg,
                wind_cardinal=_degrees_to_cardinal(deg),
                temp_f=50.0,
                temp_c=10.0,
            )
        )
    return WeatherBriefing(
        target_date="2026-11-29",
        first_warning_time="12:00 EST",
        timezone="America/New_York",
        timeline=timeline,
    )


def cmd_preview(args: argparse.Namespace) -> int:
    boats_dir: Path = args.boats_dir
    cfg, cfg_path, warnings = resolve_boat_config(
        args.boat_name, args.boat_class, boats_dir=boats_dir
    )
    for w in warnings:
        console.print(f"[yellow]Warning:[/yellow] {w}")
    if cfg is None or cfg.tuning_guide is None:
        console.print("[red]No boat configuration with tuning guide matched.[/red]")
        return 1

    pdf_path = resolve_tuning_guide_pdf_path(cfg, cfg_path, PROJECT_ROOT)
    if pdf_path is None:
        console.print(f"[red]Tuning guide PDF not found:[/red] {cfg.tuning_guide.pdf_path}")
        return 1

    profile, _, _, _, ext_warnings = extract_tuning_guide_profile(
        pdf_path,
        tuning_cache_dir(boats_dir),
        boat_class_hint=cfg.boat_class,
        sailmaker_hint=cfg.tuning_guide.sailmaker,
        model=args.model,
        refresh=False,
    )
    for w in ext_warnings:
        console.print(f"[yellow]Warning:[/yellow] {w}")

    weather = (
        None
        if args.no_forecast
        else _build_synthetic_weather(
            wind_start=args.wind_start,
            wind_end=args.wind_end,
            gust_max=args.gust,
            dir_start=args.dir_start,
            dir_end=args.dir_end,
        )
    )
    setup = match_tuning_guide_to_forecast(cfg, profile, weather_briefing=weather)

    info = Table(show_header=False, box=None, padding=(0, 1))
    info.add_column("Field", style="bold cyan", no_wrap=True)
    info.add_column("Value")
    info.add_row("Boat", f"{setup.boat_name} ({setup.boat_class})")
    info.add_row("Tuning Guide", f"{setup.tuning_guide_title} ({setup.source_pdf})")
    info.add_row("Hull Variant", setup.hull_variant_selected or "All")
    info.add_row("Sail Call", setup.sail_selection_summary or "—")
    info.add_row("Forecast", setup.forecast_wind_summary or "No forecast (Base Reference Mode)")
    if setup.primary_band:
        pb = setup.primary_band
        rng = f"{pb.wind_min_kts:g}–{pb.wind_max_kts:g} kt" if pb.wind_max_kts is not None else f"{pb.wind_min_kts:g}+ kt"
        info.add_row("Primary Band", f"{pb.band_name} ({rng}) [{pb.hull_variant} / {pb.sail_suite}]")
    if setup.transition_bands:
        tb_txt = ", ".join(f"{b.band_name} ({b.hull_variant}/{b.sail_suite})" for b in setup.transition_bands)
        info.add_row("Transition / Alt Bands", tb_txt)
    if setup.availability_note:
        info.add_row("Note", setup.availability_note)
    console.print(Panel(info, title="[bold]Boat Setup Match Preview[/bold]", border_style="cyan"))

    if setup.matched_patterns:
        pt = Table(title="Matched Wind Patterns & Guide Rules")
        pt.add_column("Detected Pattern")
        pt.add_column("Forecast Evidence")
        pt.add_column("Guide Rule")
        pt.add_column("Adjustments")
        for mp in setup.matched_patterns:
            pt.add_row(
                mp.detected_pattern,
                mp.forecast_evidence,
                mp.matched_rule_title,
                "; ".join(mp.setup_adjustments[:3]),
            )
        console.print(pt)
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage boat configurations and convert/preview PDF tuning guides."
    )
    parser.add_argument(
        "--boats-dir",
        default=DEFAULT_BOATS_DIR,
        type=Path,
        help="Root directory for boat configs and tuning guide cache (default: boats).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List configured boats and tuning guide cache status.")
    p_list.set_defaults(func=cmd_list)

    p_init = sub.add_parser("init", help="Create a new boat configuration under boats/<slug>/config.json.")
    p_init.add_argument("--boat-name", required=True, help="Boat name matching regattas.csv.")
    p_init.add_argument("--boat-class", required=True, help="Boat class matching regattas.csv (e.g., 'J/105').")
    p_init.add_argument("--tuning-pdf", default="", help="Path to tuning guide PDF.")
    p_init.add_argument("--sailmaker", default="", help="Sailmaker name (e.g., 'Doyle Sailmakers').")
    p_init.add_argument("--hull-variant", default="", help="Optional static hull variant filter.")
    p_init.add_argument("--hull-construction", default="", help="Optional hull build description.")
    p_init.add_argument(
        "--sail-selection-mode",
        choices=["auto_by_wind", "all_suites"],
        default="auto_by_wind",
        help="How sail suites are chosen (default: auto_by_wind).",
    )
    p_init.add_argument("--rig-gauge", default="", help="Rig tension gauge model (e.g., 'Loos RT-10').")
    p_init.add_argument("--sail-number", default="", help="Optional sail number.")
    p_init.add_argument("--sail-inventory", nargs="*", default=[], help="Sails carried aboard.")
    p_init.add_argument("--custom-notes", default="", help="Boat-specific tuning notes.")
    p_init.add_argument("--notes", default="", help="General boat notes.")
    p_init.add_argument("--slug", default="", help="Optional custom folder name under boats/.")
    p_init.add_argument("--include-class-in-slug", action="store_true", help="Prefix folder slug with boat class.")
    p_init.add_argument("--cf-project", default="", help="Cloudflare Pages project name (e.g., 'my-boat-briefings').")
    p_init.add_argument("--cf-branch", default="main", help="Cloudflare Pages production branch (default: main).")
    p_init.add_argument("--production-url", default="", help="Stable HTTPS production URL (defaults to https://<cf-project>.pages.dev).")
    p_init.add_argument("--create-deploy-script", action="store_true", help="Create executable scripts/deploy_<boat_slug>.sh.")
    p_init.add_argument("--scripts-dir", default=PROJECT_ROOT / "scripts", type=Path, help="Directory for deploy scripts (default: scripts).")
    p_init.add_argument("--regatta-id", default="", help="Optional regatta_id to enroll this boat into immediately.")
    p_init.add_argument("--regatta-name", default="", help="Regatta display name (only needed if regatta_id is not yet in regattas.csv).")
    p_init.add_argument("--regatta-url", default="", help="Optional regatta notice-board display URL.")
    p_init.add_argument("--input", default=PROJECT_ROOT / "regattas.csv", type=Path, help="Path to regattas.csv (default: regattas.csv).")
    p_init.add_argument("--output-dir", default=PROJECT_ROOT / "regattas", type=Path, help="Root regattas directory (default: regattas).")
    p_init.add_argument("--ingest", action="store_true", help="Immediately convert & extract the tuning guide PDF.")
    p_init.add_argument("--model", default=None, help="Optional Gemini model override for ingestion.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config.json or deploy script.")
    p_init.set_defaults(func=cmd_init)

    p_enroll = sub.add_parser(
        "enroll",
        help="Enroll an existing configured boat in a regatta (updates regattas.csv and scaffolds feedback/telemetry/briefings folders).",
    )
    p_enroll.add_argument("--boat-name", required=True, help="Configured boat name.")
    p_enroll.add_argument("--boat-class", default=None, help="Optional boat class disambiguator.")
    p_enroll.add_argument("--regatta-id", required=True, help="Target regatta_id (from regattas.csv or new).")
    p_enroll.add_argument("--regatta-name", default="", help="Regatta display name (only needed if regatta_id is not yet in regattas.csv).")
    p_enroll.add_argument("--regatta-url", default="", help="Optional regatta notice-board display URL.")
    p_enroll.add_argument("--input", default=PROJECT_ROOT / "regattas.csv", type=Path, help="Path to regattas.csv (default: regattas.csv).")
    p_enroll.add_argument("--output-dir", default=PROJECT_ROOT / "regattas", type=Path, help="Root regattas directory (default: regattas).")
    p_enroll.add_argument("--create-deploy-script", action="store_true", help="Create executable scripts/deploy_<boat_slug>.sh.")
    p_enroll.add_argument("--scripts-dir", default=PROJECT_ROOT / "scripts", type=Path, help="Directory for deploy scripts (default: scripts).")
    p_enroll.add_argument("--force", action="store_true", help="Overwrite existing deploy script if present.")
    p_enroll.set_defaults(func=cmd_enroll)

    p_ingest = sub.add_parser("ingest", help="Convert tuning guide PDF(s) to cached Markdown + structured JSON.")
    p_ingest.add_argument("--boat-name", default=None, help="Ingest tuning guide for one configured boat.")
    p_ingest.add_argument("--boat-class", default=None, help="Boat class hint / disambiguator.")
    p_ingest.add_argument("--pdf", default=None, help="Ingest a standalone PDF file directly.")
    p_ingest.add_argument("--sailmaker", default="", help="Optional sailmaker hint for standalone PDF.")
    p_ingest.add_argument("--model", default=None, help="Optional Gemini model override.")
    p_ingest.add_argument("--refresh", action="store_true", help="Force re-conversion even if cached.")
    p_ingest.set_defaults(func=cmd_ingest)

    p_prev = sub.add_parser("preview", help="Preview wind-pattern matching for a boat against sample wind conditions.")
    p_prev.add_argument("--boat-name", required=True, help="Configured boat name.")
    p_prev.add_argument("--boat-class", default=None, help="Optional boat class.")
    p_prev.add_argument("--wind-start", type=float, default=8.0, help="Starting sustained wind in knots (default: 8.0).")
    p_prev.add_argument("--wind-end", type=float, default=14.0, help="Ending sustained wind in knots (default: 14.0).")
    p_prev.add_argument("--gust", type=float, default=18.0, help="Peak gust speed in knots (default: 18.0).")
    p_prev.add_argument("--dir-start", type=int, default=310, help="Starting wind direction deg T (default: 310).")
    p_prev.add_argument("--dir-end", type=int, default=330, help="Ending wind direction deg T (default: 330).")
    p_prev.add_argument("--no-forecast", action="store_true", help="Preview Base Rig Setup fallback with no forecast.")
    p_prev.add_argument("--model", default=None, help="Optional Gemini model override if cache miss.")
    p_prev.set_defaults(func=cmd_preview)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
