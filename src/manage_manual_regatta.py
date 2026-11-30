import argparse
import csv
import sys
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

# Allow running directly via `python src/manage_manual_regatta.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.models.regatta import RegattaInput, load_regattas_from_csv
from src.providers.manual import (
    DEFAULT_DOCUMENTS_SUBDIR,
    DEFAULT_FLEET_SUBDIR,
    DEFAULT_RESULTS_SUBDIR,
    ManualProvider,
    ManualRegattaConfig,
    resolve_manual_folders,
    save_manual_config,
)
from src.tools.documents import extract_course_diagram_images

console = Console()

_CSV_FIELDS = ["regatta_id", "name", "provider", "url", "boat_class", "boat_name"]


def _append_regatta_to_csv(csv_path: Path, regatta: RegattaInput) -> bool:
    """Append regatta row to CSV if not already present. Returns True if appended."""
    existing_rows: list[dict[str, str]] = []
    fieldnames = list(_CSV_FIELDS)

    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames:
                fieldnames = [fn.strip() for fn in reader.fieldnames if fn]
                for req in _CSV_FIELDS:
                    if req not in fieldnames:
                        fieldnames.append(req)
            for row in reader:
                cleaned = {(k.strip() if k else ""): (v or "").strip() for k, v in row.items()}
                if any(cleaned.values()):
                    existing_rows.append(cleaned)

    for row in existing_rows:
        if (
            row.get("regatta_id") == regatta.regatta_id
            and (row.get("boat_name") or "").lower() == (regatta.boat_name or "").lower()
            and (row.get("boat_class") or "").lower() == (regatta.boat_class or "").lower()
        ):
            return False

    existing_rows.append(
        {
            "regatta_id": regatta.regatta_id,
            "name": regatta.name,
            "provider": "manual",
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


def cmd_init(args: argparse.Namespace) -> int:
    regatta = RegattaInput(
        regatta_id=args.regatta_id,
        name=args.name,
        provider="manual",
        url=args.url,
        boat_class=args.boat_class,
        boat_name=args.boat_name,
    )
    regatta_dir = args.output_dir / regatta.slug
    regatta_dir.mkdir(parents=True, exist_ok=True)

    config = ManualRegattaConfig(
        documents_dir=args.docs_dir or str(DEFAULT_DOCUMENTS_SUBDIR),
        results_dir=args.results_dir or str(DEFAULT_RESULTS_SUBDIR),
        fleet_dir=args.fleet_dir or str(DEFAULT_FLEET_SUBDIR),
        event_url=args.url or "",
        venue_name=args.venue or "",
        venue_address=args.venue_address or "",
        description=args.description or "",
        notices=list(args.notice or []),
    )

    config_path = save_manual_config(config, regatta_dir)
    folders = resolve_manual_folders(regatta_dir, config)
    for folder in folders.values():
        folder.mkdir(parents=True, exist_ok=True)
    (regatta_dir / "feedback").mkdir(parents=True, exist_ok=True)

    csv_status = "Not modified (pass --add-to-csv to append)"
    if args.add_to_csv:
        added = _append_regatta_to_csv(args.input, regatta)
        csv_status = (
            f"Appended row to {args.input}"
            if added
            else f"Matching row already exists in {args.input}"
        )

    table = Table(show_header=False, box=None, padding=(0, 1))
    table.add_column("Field", style="bold cyan", no_wrap=True)
    table.add_column("Value")
    table.add_row("Regatta", f"{regatta.name} (manual#{regatta.regatta_id})")
    table.add_row("Folder", str(regatta_dir))
    table.add_row("Config", str(config_path))
    table.add_row("Documents Drop Folder", str(folders["documents_dir"]))
    table.add_row("Results Drop Folder", str(folders["results_dir"]))
    table.add_row("Fleet Drop Folder", str(folders["fleet_dir"]))
    table.add_row("CSV", csv_status)
    console.print(Panel(table, title="[bold green]Manual Regatta Initialized[/bold green]", border_style="green"))
    console.print(
        "\nNext steps:\n"
        f"  1. Copy NOR, SI, Amendment, and Course Diagram files into: [cyan]{folders['documents_dir']}[/cyan]\n"
        f"  2. Copy race results (CSV/TSV/HTML/PDF/MD) into:          [cyan]{folders['results_dir']}[/cyan]\n"
        f"  3. Verify ingestion: [bold].venv/bin/python src/manage_manual_regatta.py sync --regatta-id {regatta.regatta_id}[/bold]"
    )
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    regattas = load_regattas_from_csv(args.input)
    manual_rows = [
        r for r in regattas
        if r.provider in ("manual", "local")
        and (not args.regatta_id or r.regatta_id == args.regatta_id.strip())
    ]
    # Deduplicate by slug (multiple boats may share one regatta)
    unique_regattas: list[RegattaInput] = []
    seen_slugs: set[str] = set()
    for r in manual_rows:
        if r.slug not in seen_slugs:
            seen_slugs.add(r.slug)
            unique_regattas.append(r)

    if not unique_regattas:
        console.print(
            f"[red]No manual regatta rows found in {args.input}"
            + (f" matching regatta_id='{args.regatta_id}'" if args.regatta_id else "")
            + ".[/red]"
        )
        return 1

    provider = ManualProvider()
    for regatta in unique_regattas:
        regatta_dir = args.output_dir / regatta.slug
        folders = resolve_manual_folders(regatta_dir)
        doc_result = provider.ensure_documents(regatta, regatta_dir, refresh=args.refresh)
        diagrams = extract_course_diagram_images(doc_result.documents, regatta_dir / "images")
        res_result = provider.ensure_results(regatta, regatta_dir, refresh=args.refresh)
        fleet_result = provider.ensure_fleet_entries(regatta, regatta_dir, refresh=args.refresh)
        overview = provider.fetch_event_overview(regatta, regatta_dir, refresh=args.refresh)

        table = Table(show_header=False, box=None, padding=(0, 1))
        table.add_column("Field", style="bold cyan", no_wrap=True)
        table.add_column("Value")
        table.add_row("Regatta Dir", str(regatta_dir))
        table.add_row("Documents Source", str(folders["documents_dir"]))
        table.add_row(
            "Documents Converted",
            f"{len(doc_result.documents)} doc(s)"
            + (
                ": " + ", ".join(f"{d.title} [{d.category}]" for d in doc_result.documents)
                if doc_result.documents
                else ""
            ),
        )
        table.add_row("Course Diagrams", f"{len(diagrams)} rendered PNG page(s)")
        table.add_row("Results Source", str(folders["results_dir"]))
        if res_result.divisions:
            div_summary = ", ".join(
                f"{d.division} ({d.boats_count} boats, {d.races_completed} race(s))"
                for d in res_result.divisions
            )
            table.add_row("Results Divisions", div_summary)
        else:
            table.add_row("Results Divisions", "None yet")
        total_fleet_boats = sum(d.boats_count for d in fleet_result.divisions)
        table.add_row(
            "Fleet Entries",
            f"{total_fleet_boats} boat(s) in {len(fleet_result.divisions)} division(s)"
            if fleet_result.divisions
            else "None (optional)",
        )
        table.add_row("Overview URL", overview.event_url)

        all_warnings = doc_result.errors + [
            w for w in res_result.warnings if "No posted race results found" not in w
        ]
        if all_warnings:
            table.add_row("Warnings", "\n".join(f"- {w}" for w in all_warnings))

        console.print(
            Panel(table, title=f"[bold]{regatta.name} (manual#{regatta.regatta_id})[/bold]", border_style="cyan")
        )
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Scaffold and sync manual regattas (locally copied race documents, results, and fleet entries)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create manual regatta drop folders and manual_config.json.")
    p_init.add_argument("--regatta-id", required=True, help="Unique regatta slug/ID (e.g., 2026-club-spring).")
    p_init.add_argument("--name", required=True, help="Human-readable regatta name.")
    p_init.add_argument("--output-dir", default=Path("regattas"), type=Path, help="Root regattas directory.")
    p_init.add_argument("--input", default=Path("regattas.csv"), type=Path, help="CSV file to update with --add-to-csv.")
    p_init.add_argument("--docs-dir", default=None, help="Custom documents folder (relative or absolute).")
    p_init.add_argument("--results-dir", default=None, help="Custom results folder (relative or absolute).")
    p_init.add_argument("--fleet-dir", default=None, help="Custom fleet entries folder (relative or absolute).")
    p_init.add_argument("--url", default=None, help="Optional reference event URL (display only, never scraped).")
    p_init.add_argument("--venue", default=None, help="Optional venue / yacht club name.")
    p_init.add_argument("--venue-address", default=None, help="Optional venue city/state/address.")
    p_init.add_argument("--description", default=None, help="Optional short event description.")
    p_init.add_argument("--notice", action="append", default=[], help="Optional manual notice (repeatable).")
    p_init.add_argument("--boat-class", default=None, help="Optional boat class for --add-to-csv.")
    p_init.add_argument("--boat-name", default=None, help="Optional boat name for --add-to-csv.")
    p_init.add_argument("--add-to-csv", action="store_true", help="Append the regatta row to regattas.csv.")
    p_init.set_defaults(func=cmd_init)

    p_sync = sub.add_parser("sync", help="Ingest manual documents, results, and fleet files standalone.")
    p_sync.add_argument("--input", default=Path("regattas.csv"), type=Path, help="Input CSV file (default: regattas.csv).")
    p_sync.add_argument("--output-dir", default=Path("regattas"), type=Path, help="Root regattas directory.")
    p_sync.add_argument("--regatta-id", default=None, help="Optional regatta_id filter.")
    p_sync.add_argument("--refresh", action="store_true", help="Force re-conversion of all manual files.")
    p_sync.set_defaults(func=cmd_sync)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
