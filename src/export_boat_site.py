"""Export isolated, per-boat static web bundles ready for one-command Cloudflare Pages deployment.

Each exported bundle (`dist/<boat_slug>/`) contains ONLY that boat's briefings, Forecast Timeline
and Tides & Currents detail pages, Quick-Tune & Pattern Adjustments, shared course diagrams/images
referenced by those briefings, and strictly that boat's own referenced feedback files — with zero
cross-boat links, raw weather/PDF caches, or search-engine indexing.

Usage:
    # Export isolated static bundles for every boat found under regattas/
    .venv/bin/python src/export_boat_site.py

    # Export a single boat only
    .venv/bin/python src/export_boat_site.py --boat-name "Dragonfly"

    # Export and deploy directly to Cloudflare Pages in one command (after `npx wrangler login`)
    .venv/bin/python src/export_boat_site.py --boat-name "Dragonfly" --deploy
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

# Allow running directly via `python src/export_boat_site.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.models.boat import BoatConfig, HostingConfig
from src.models.briefing import RegattaBriefing
from src.render.briefing_renderer import write_briefing_outputs, write_master_hub
from src.tools.boats import DEFAULT_BOATS_DIR, boat_folder_slug, discover_boat_configs, normalize_alnum

console = Console()

_ROBOTS_TXT = "User-agent: *\nDisallow: /\n"
_CLOUDFLARE_HEADERS = (
    "/*\n"
    "  X-Robots-Tag: noindex, nofollow\n"
    "  X-Content-Type-Options: nosniff\n"
    "  Referrer-Policy: no-referrer\n"
)


@dataclass
class BoatSiteExportResult:
    boat_slug: str
    boat_name: str
    bundle_dir: Path
    project_name: str
    branch: str
    production_url: str
    regattas_count: int
    briefings_count: int
    files_count: int
    total_bytes: int
    missing_assets: list[str] = field(default_factory=list)

    @property
    def deploy_command(self) -> str:
        return (
            f"npx wrangler pages deploy {self.bundle_dir} "
            f"--project-name {self.project_name} --branch {self.branch}"
        )


def resolve_boat_hosting(
    boat_slug: str,
    *,
    boat_name_hint: str | None = None,
    boats_dir: Path = DEFAULT_BOATS_DIR,
) -> HostingConfig | None:
    """Load optional `hosting` settings from `boats/<boat_slug>/config.json` when configured."""
    target_norm = normalize_alnum(boat_name_hint or boat_slug)
    try:
        configs, _ = discover_boat_configs(boats_dir)
    except Exception:
        return None
    for cfg_path, cfg in configs:
        if cfg_path.parent.name == boat_slug or normalize_alnum(cfg.boat_name) == target_norm:
            return cfg.hosting
    return None


def cloudflare_project_name(boat_slug: str, *, suffix: str = "briefings") -> str:
    """Return a valid Cloudflare Pages project name (`[a-z0-9-]`) for a boat slug."""
    base = re.sub(r"[^a-z0-9]+", "-", boat_slug.lower()).strip("-") or "boat"
    clean_suffix = re.sub(r"[^a-z0-9]+", "-", (suffix or "").lower()).strip("-")
    name = f"{base}-{clean_suffix}" if clean_suffix else base
    return name[:58].rstrip("-")


def _safe_load_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def discover_exportable_boats(regattas_dir: Path) -> list[tuple[str, str]]:
    """Discover all `(boat_slug, display_name)` pairs that have generated briefings under `regattas_dir`."""
    if not regattas_dir.exists():
        return []
    found: dict[str, str] = {}
    for regatta_dir in sorted(regattas_dir.iterdir()):
        if not regatta_dir.is_dir():
            continue
        briefings_dir = regatta_dir / "briefings"
        if not briefings_dir.is_dir():
            continue

        # 1. Per-boat subfolders (canonical layout)
        for subdir in sorted(briefings_dir.iterdir()):
            if not subdir.is_dir() or subdir.name.startswith(".") or subdir.name.startswith("_"):
                continue
            jsons = sorted(subdir.glob("*.json"))
            if not jsons:
                continue
            slug = subdir.name
            display = slug.replace("_", " ").title()
            for jf in jsons:
                data = _safe_load_json(jf)
                if data and data.get("boat_name_focus"):
                    display = str(data["boat_name_focus"]).strip()
                    break
            found[slug] = display

        # 2. Legacy root-level briefings carrying an explicit boat_name_focus
        for jf in sorted(briefings_dir.glob("*.json")):
            data = _safe_load_json(jf)
            boat_focus = str((data or {}).get("boat_name_focus") or "").strip()
            if not boat_focus:
                continue
            slug = boat_folder_slug(boat_focus)
            found.setdefault(slug, boat_focus)

    return sorted(found.items(), key=lambda kv: kv[0])


def collect_boat_briefings(
    regattas_dir: Path,
    boat_slug: str,
    *,
    boat_name_hint: str | None = None,
    regatta_id: str | None = None,
    include_shared: bool = False,
) -> tuple[str, list[tuple[Path, str, RegattaBriefing]]]:
    """Collect all validated briefings belonging strictly to `boat_slug` across regattas."""
    target_norm = normalize_alnum(boat_name_hint or boat_slug)
    display_name = boat_name_hint or boat_slug.replace("_", " ").title()
    collected: list[tuple[Path, str, RegattaBriefing]] = []

    if not regattas_dir.exists():
        return display_name, collected

    for regatta_dir in sorted(regattas_dir.iterdir()):
        if not regatta_dir.is_dir():
            continue
        briefings_dir = regatta_dir / "briefings"
        if not briefings_dir.is_dir():
            continue

        regatta_stems: dict[str, RegattaBriefing] = {}

        # 1. Canonical per-boat subfolder (`briefings/<boat_slug>/*.json`)
        boat_subdir = briefings_dir / boat_slug
        if boat_subdir.is_dir():
            for jf in sorted(boat_subdir.glob("*.json")):
                try:
                    briefing = RegattaBriefing.model_validate_json(jf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if regatta_id and briefing.regatta_id != regatta_id.strip():
                    continue
                if briefing.boat_name_focus:
                    display_name = briefing.boat_name_focus
                regatta_stems[jf.stem] = briefing

        # 2. Legacy root-level briefings tagged with this exact boat_name_focus
        shared_candidates: list[tuple[str, RegattaBriefing]] = []
        for jf in sorted(briefings_dir.glob("*.json")):
            if jf.stem in regatta_stems:
                continue
            try:
                briefing = RegattaBriefing.model_validate_json(jf.read_text(encoding="utf-8"))
            except Exception:
                continue
            if regatta_id and briefing.regatta_id != regatta_id.strip():
                continue
            focus = (briefing.boat_name_focus or "").strip()
            if focus:
                if normalize_alnum(focus) == target_norm:
                    display_name = focus
                    regatta_stems[jf.stem] = briefing
            elif (
                include_shared
                and briefing.competitor_feedback is None
                and briefing.boat_setup_briefing is None
            ):
                shared_candidates.append((jf.stem, briefing))

        if include_shared and regatta_stems:
            for stem, shared_br in shared_candidates:
                regatta_stems.setdefault(stem, shared_br)

        _phase_order = {"pre_regatta": 0, "pre_day": 1, "end_of_day": 2}
        for stem in sorted(
            regatta_stems,
            key=lambda s: (_phase_order.get(regatta_stems[s].phase, 9), s),
        ):
            collected.append((regatta_dir, stem, regatta_stems[stem]))

    return display_name, collected


def collect_shared_briefings(
    regattas_dir: Path,
    *,
    regatta_id: str | None = None,
) -> list[tuple[Path, str, RegattaBriefing]]:
    """Collect strictly boat-agnostic (shared/generic) briefings from root `briefings/*.json`.

    Never enters per-boat subfolders (`briefings/<boat_slug>/`) and strictly excludes any root
    briefing with a `boat_name_focus`, `competitor_feedback`, or `boat_setup_briefing` so
    private boat data can never leak into a shared regatta site.
    """
    collected: list[tuple[Path, str, RegattaBriefing]] = []
    if not regattas_dir.exists():
        return collected

    for regatta_dir in sorted(regattas_dir.iterdir()):
        if not regatta_dir.is_dir():
            continue
        briefings_dir = regatta_dir / "briefings"
        if not briefings_dir.is_dir():
            continue

        for jf in sorted(briefings_dir.glob("*.json")):
            try:
                briefing = RegattaBriefing.model_validate_json(jf.read_text(encoding="utf-8"))
            except Exception:
                continue
            if regatta_id and briefing.regatta_id != regatta_id.strip():
                continue
            if (briefing.boat_name_focus or "").strip():
                continue
            if (
                briefing.competitor_feedback is not None
                or briefing.boat_setup_briefing is not None
                or briefing.plan_execution_review is not None
                or briefing.race_telemetry is not None
            ):
                continue
            collected.append((regatta_dir, jf.stem, briefing))

    _phase_order = {"pre_regatta": 0, "pre_day": 1, "end_of_day": 2}
    collected.sort(key=lambda item: (item[0].name, _phase_order.get(item[2].phase, 9), item[1]))
    return collected


def _copy_if_within(src_root: Path, rel_path: str, dst_root: Path) -> tuple[bool, str]:
    """Copy a relative file strictly inside `src_root` to matching relative path under `dst_root`."""
    cleaned = rel_path.strip().lstrip("/")
    if not cleaned:
        return True, ""
    root_resolved = src_root.resolve()
    src_path = (src_root / cleaned).resolve()
    try:
        rel_inside = src_path.relative_to(root_resolved)
    except ValueError:
        return False, rel_path
    if not src_path.is_file():
        return False, rel_path
    dst_path = dst_root / rel_inside
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_path, dst_path)
    return True, ""


def _copy_referenced_assets(
    briefing: RegattaBriefing,
    src_regatta_dir: Path,
    dst_regatta_dir: Path,
    *,
    boat_slug: str | None = None,
) -> list[str]:
    """Copy ONLY course diagram images and this boat's feedback files referenced by `briefing`."""
    missing: list[str] = []

    # 1. Referenced course diagram images (e.g. `../images/foo.png` -> `images/foo.png`)
    if briefing.course_info and briefing.course_info.diagram_images:
        for diag in briefing.course_info.diagram_images:
            raw = (diag.image_path or "").strip()
            if not raw or raw.startswith(("http://", "https://")):
                continue
            # Strip leading ../ segments pointing from briefings/ to regatta root
            norm = raw
            while norm.startswith("../"):
                norm = norm[3:]
            ok, miss = _copy_if_within(src_regatta_dir, norm, dst_regatta_dir)
            if not ok and miss:
                missing.append(f"{src_regatta_dir.name}/{norm}")

    # 1b. Referenced modeled current map snapshots (e.g. `../images/currents_...png` -> `images/currents_...png`)
    if (
        briefing.tidal_current_briefing
        and briefing.tidal_current_briefing.modeled_currents
        and briefing.tidal_current_briefing.modeled_currents.snapshot_images
    ):
        for snap in briefing.tidal_current_briefing.modeled_currents.snapshot_images:
            raw = (snap.image_path or "").strip()
            if not raw or raw.startswith(("http://", "https://")):
                continue
            norm = raw
            while norm.startswith("../"):
                norm = norm[3:]
            ok, miss = _copy_if_within(src_regatta_dir, norm, dst_regatta_dir)
            if not ok and miss:
                missing.append(f"{src_regatta_dir.name}/{norm}")

    # 1c. Referenced Vakaros telemetry GPS track map PNGs (strictly owned by this boat only)
    if briefing.race_telemetry and briefing.race_telemetry.races:
        tel_owner_ok = True
        if boat_slug:
            rt_boat = (briefing.race_telemetry.boat_name or "").strip()
            if rt_boat and boat_folder_slug(rt_boat) != boat_slug:
                tel_owner_ok = False
        if tel_owner_ok:
            for race_rec in briefing.race_telemetry.races:
                if race_rec.track_map and race_rec.track_map.image_path:
                    raw = (race_rec.track_map.image_path or "").strip()
                    if not raw or raw.startswith(("http://", "https://")):
                        continue
                    norm = raw
                    while norm.startswith("../"):
                        norm = norm[3:]
                    # Enforce that per-boat track images under images/<slug>/ belong strictly to boat_slug
                    parts = Path(norm).parts
                    if boat_slug and len(parts) >= 3 and parts[0] == "images" and parts[1] != boat_slug:
                        continue
                    ok, miss = _copy_if_within(src_regatta_dir, norm, dst_regatta_dir)
                    if not ok and miss:
                        missing.append(f"{src_regatta_dir.name}/{norm}")

    # 2. Referenced feedback files belonging strictly to this boat's briefing
    if briefing.competitor_feedback:
        fb_names: list[str] = list(briefing.competitor_feedback.source_files or [])
        for note in briefing.competitor_feedback.competitor_notes or []:
            if note.source_file and note.source_file not in fb_names:
                fb_names.append(note.source_file)
        src_fb_dir = src_regatta_dir / "feedback"
        dst_fb_dir = dst_regatta_dir / "feedback"
        for fname in fb_names:
            ok, miss = _copy_if_within(src_fb_dir, fname, dst_fb_dir)
            if not ok and miss:
                missing.append(f"{src_regatta_dir.name}/feedback/{fname}")

    return missing


def export_boat_bundle(
    regattas_dir: Path,
    output_dir: Path,
    boat_slug: str,
    *,
    boat_name_hint: str | None = None,
    boats_dir: Path = DEFAULT_BOATS_DIR,
    regatta_id: str | None = None,
    include_shared: bool = False,
    project_name: str | None = None,
    branch: str | None = None,
    project_suffix: str = "briefings",
    clean: bool = True,
) -> BoatSiteExportResult:
    """Build an isolated static web bundle for one boat at `output_dir / boat_slug`."""
    display_name, items = collect_boat_briefings(
        regattas_dir,
        boat_slug,
        boat_name_hint=boat_name_hint,
        regatta_id=regatta_id,
        include_shared=include_shared,
    )
    if not items:
        raise ValueError(
            f"No briefings found for boat '{boat_name_hint or boat_slug}' in {regattas_dir}."
        )

    bundle_dir = output_dir / boat_slug
    if clean and bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    bundle_dir.mkdir(parents=True, exist_ok=True)

    missing_assets: list[str] = []
    seen_regattas: set[str] = set()
    for src_regatta_dir, stem, briefing in items:
        dst_regatta_dir = bundle_dir / src_regatta_dir.name
        dst_briefings_dir = dst_regatta_dir / "briefings"
        seen_regattas.add(src_regatta_dir.name)

        missing_assets.extend(
            _copy_referenced_assets(briefing, src_regatta_dir, dst_regatta_dir, boat_slug=boat_slug)
        )
        # Render cleanly at root of each regatta's briefings/ inside this boat's isolated site
        write_briefing_outputs(briefing, dst_briefings_dir, stem=stem, boat_slug=None)

    write_master_hub(
        bundle_dir,
        title=f"{display_name} — Sailing Briefings",
        subtitle="Isolated per-boat race briefings, weather timelines, tides & currents, and tuning references",
    )
    (bundle_dir / "robots.txt").write_text(_ROBOTS_TXT, encoding="utf-8")
    (bundle_dir / "_headers").write_text(_CLOUDFLARE_HEADERS, encoding="utf-8")

    files = [p for p in bundle_dir.rglob("*") if p.is_file()]
    total_bytes = sum(p.stat().st_size for p in files)

    hosting = resolve_boat_hosting(boat_slug, boat_name_hint=display_name, boats_dir=boats_dir)
    eff_project = (
        project_name
        or (hosting.project_name if hosting and hosting.project_name else "")
        or cloudflare_project_name(boat_slug, suffix=project_suffix)
    )
    eff_branch = branch or (hosting.branch if hosting and hosting.branch else "") or "main"
    eff_url = (
        (hosting.production_url if hosting and hosting.production_url and not project_name else "")
        or f"https://{eff_project}.pages.dev"
    )

    return BoatSiteExportResult(
        boat_slug=boat_slug,
        boat_name=display_name,
        bundle_dir=bundle_dir,
        project_name=eff_project,
        branch=eff_branch,
        production_url=eff_url,
        regattas_count=len(seen_regattas),
        briefings_count=len(items),
        files_count=len(files),
        total_bytes=total_bytes,
        missing_assets=sorted(set(missing_assets)),
    )


def export_shared_bundle(
    regattas_dir: Path,
    output_dir: Path,
    *,
    regatta_id: str | None = None,
    project_name: str = "regatta-briefings",
    site_title: str | None = None,
    branch: str = "main",
    clean: bool = True,
) -> BoatSiteExportResult:
    """Build an isolated static web bundle containing ONLY generic (boat-agnostic) regatta briefings."""
    items = collect_shared_briefings(regattas_dir, regatta_id=regatta_id)
    if not items:
        id_hint = f" for regatta_id='{regatta_id}'" if regatta_id else ""
        raise ValueError(
            f"No generic (boat-agnostic) briefings found{id_hint} in {regattas_dir}. "
            "Generate briefings for a regattas.csv row with a blank boat_name first."
        )

    eff_project = cloudflare_project_name(project_name, suffix="")
    eff_branch = branch or "main"
    eff_url = f"https://{eff_project}.pages.dev"
    bundle_dir = output_dir / eff_project
    if clean and bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    bundle_dir.mkdir(parents=True, exist_ok=True)

    missing_assets: list[str] = []
    seen_regattas: set[str] = set()
    regatta_names: list[str] = []
    for src_regatta_dir, stem, briefing in items:
        dst_regatta_dir = bundle_dir / src_regatta_dir.name
        dst_briefings_dir = dst_regatta_dir / "briefings"
        seen_regattas.add(src_regatta_dir.name)
        if briefing.regatta_name and briefing.regatta_name not in regatta_names:
            regatta_names.append(briefing.regatta_name)

        missing_assets.extend(
            _copy_referenced_assets(briefing, src_regatta_dir, dst_regatta_dir, boat_slug=None)
        )
        write_briefing_outputs(briefing, dst_briefings_dir, stem=stem, boat_slug=None)

    display_title = (
        site_title
        or (f"{regatta_names[0]} — Regatta Briefings" if len(regatta_names) == 1 else "Sailing Regatta Briefings")
    )
    write_master_hub(
        bundle_dir,
        title=display_title,
        subtitle="Race briefings, weather timelines, tides & currents, and course diagrams",
    )
    (bundle_dir / "robots.txt").write_text(_ROBOTS_TXT, encoding="utf-8")
    (bundle_dir / "_headers").write_text(_CLOUDFLARE_HEADERS, encoding="utf-8")

    files = [p for p in bundle_dir.rglob("*") if p.is_file()]
    total_bytes = sum(p.stat().st_size for p in files)

    return BoatSiteExportResult(
        boat_slug=eff_project,
        boat_name=display_title,
        bundle_dir=bundle_dir,
        project_name=eff_project,
        branch=eff_branch,
        production_url=eff_url,
        regattas_count=len(seen_regattas),
        briefings_count=len(items),
        files_count=len(files),
        total_bytes=total_bytes,
        missing_assets=sorted(set(missing_assets)),
    )


def deploy_to_cloudflare_pages(result: BoatSiteExportResult) -> int:
    """Deploy an exported static bundle to Cloudflare Pages production branch using `npx wrangler`."""
    cmd = [
        "npx",
        "wrangler",
        "pages",
        "deploy",
        str(result.bundle_dir),
        "--project-name",
        result.project_name,
        "--branch",
        result.branch,
    ]
    console.print(
        f"[bold cyan]Deploying {result.boat_name}[/bold cyan] "
        f"→ [underline]{result.production_url}[/underline]: {' '.join(cmd)}"
    )
    proc = subprocess.run(cmd)
    if proc.returncode == 0:
        console.print(
            f"[bold green]Live URL ({result.boat_name}):[/bold green] "
            f"[underline]{result.production_url}[/underline]"
        )
    return proc.returncode


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Export isolated, per-boat static HTML bundles (ready for Cloudflare Pages) "
            "from generated briefings under regattas/."
        )
    )
    parser.add_argument(
        "--regattas-dir",
        type=Path,
        default=Path("regattas"),
        help="Source regattas directory containing generated briefings (default: regattas).",
    )
    parser.add_argument(
        "--boats-dir",
        type=Path,
        default=DEFAULT_BOATS_DIR,
        help="Directory containing per-boat config.json files with optional hosting targets (default: boats).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("dist"),
        help="Output root where per-boat bundles are written to <output-dir>/<boat_slug>/ (default: dist).",
    )
    parser.add_argument(
        "--boat-name",
        default=None,
        help="Export only a single boat (e.g., 'Dragonfly' or 'Velvet Hammer'). Omit to export all boats.",
    )
    parser.add_argument(
        "--regatta-id",
        default=None,
        help="Optional regatta_id filter (e.g., '50577').",
    )
    parser.add_argument(
        "--shared",
        action="store_true",
        help="Export a standalone generic (boat-agnostic) regatta site containing only shared briefings (excludes all boat-specific briefings).",
    )
    parser.add_argument(
        "--site-title",
        default=None,
        help="Optional custom hub title when exporting a --shared site.",
    )
    parser.add_argument(
        "--include-shared",
        action="store_true",
        help="Also include boat-agnostic regatta briefings (e.g., pre_regatta) that contain no private feedback or tuning.",
    )
    parser.add_argument(
        "--project-name",
        default=None,
        help="Explicit Cloudflare Pages project name (only valid when exporting a single boat).",
    )
    parser.add_argument(
        "--branch",
        default=None,
        help="Override Cloudflare Pages deploy branch (default: boat config hosting.branch or 'main').",
    )
    parser.add_argument(
        "--project-suffix",
        default="briefings",
        help="Suffix appended to boat slug for Cloudflare Pages project names (default: briefings).",
    )
    parser.add_argument(
        "--deploy",
        action="store_true",
        help="Run `npx wrangler pages deploy` for each exported bundle immediately after export.",
    )
    return parser


def _format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.shared:
        if args.boat_name:
            console.print("[red]--shared cannot be combined with --boat-name.[/red]")
            return 1
        eff_project = args.project_name or (
            f"regatta-{args.regatta_id}-briefings" if args.regatta_id else "regatta-briefings"
        )
        try:
            res = export_shared_bundle(
                args.regattas_dir,
                args.output_dir,
                regatta_id=args.regatta_id,
                project_name=eff_project,
                site_title=args.site_title,
                branch=args.branch or "main",
            )
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")
            return 1
        results = [res]
    else:
        discovered = discover_exportable_boats(args.regattas_dir)
        if args.boat_name:
            target_slug = boat_folder_slug(args.boat_name)
            target_norm = normalize_alnum(args.boat_name)
            matches = [
                (slug, name)
                for slug, name in discovered
                if slug == target_slug or normalize_alnum(name) == target_norm
            ]
            targets = matches or [(target_slug, args.boat_name.strip())]
        else:
            targets = discovered

        if not targets:
            console.print(
                f"[red]No boat-specific briefings found under {args.regattas_dir}.[/red]"
            )
            return 1

        if args.project_name and len(targets) > 1:
            console.print(
                "[red]--project-name can only be used when exporting a single boat (--boat-name).[/red]"
            )
            return 1

        results = []
        for slug, name in targets:
            try:
                res = export_boat_bundle(
                    args.regattas_dir,
                    args.output_dir,
                    slug,
                    boat_name_hint=name,
                    boats_dir=args.boats_dir,
                    regatta_id=args.regatta_id,
                    include_shared=args.include_shared,
                    project_name=args.project_name,
                    branch=args.branch,
                    project_suffix=args.project_suffix,
                )
                results.append(res)
            except ValueError as exc:
                console.print(f"[yellow]Skipping {name}: {exc}[/yellow]")

        if not results:
            return 1

    table = Table(title="Exported Per-Boat Static Bundles")
    table.add_column("Boat", style="bold cyan")
    table.add_column("Briefings", justify="right")
    table.add_column("Files / Size", justify="right")
    table.add_column("Live Production URL", style="blue")
    table.add_column("Cloudflare Pages Deploy Command", style="green")
    for r in results:
        table.add_row(
            r.boat_name,
            f"{r.briefings_count} ({r.regattas_count} regatta)",
            f"{r.files_count} ({_format_size(r.total_bytes)})",
            r.production_url,
            r.deploy_command,
        )
    console.print(table)

    for r in results:
        if r.missing_assets:
            console.print(
                Panel(
                    "\n".join(f"- {m}" for m in r.missing_assets),
                    title=f"[yellow]Note: {len(r.missing_assets)} referenced source asset(s) not found on disk ({r.boat_name})[/yellow]",
                    border_style="yellow",
                )
            )

    if args.deploy:
        for r in results:
            rc = deploy_to_cloudflare_pages(r)
            if rc != 0:
                console.print(
                    f"[red]Deployment failed for {r.boat_name} (exit code {rc}).[/red]"
                )
                return rc

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
