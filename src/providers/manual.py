import csv
import hashlib
import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any
from pydantic import BaseModel, Field

from src.models.briefing import (
    BoatEntry,
    EventPageMetadata,
    FleetDivisionEntries,
    FleetEntriesResult,
    ResultsExtractionResult,
    StartingSequenceEntry,
)
from src.models.regatta import (
    DocumentCategory,
    EventDocument,
    RegattaExtractionResult,
    RegattaInput,
    classify_document,
    sanitize_filename,
)
from src.providers.base import RegattaProvider
from src.tools.documents import (
    convert_pdf_to_markdown,
    convert_text_or_html_to_markdown,
    write_regatta_manifest,
)
from src.tools.fleet import (
    _merge_equivalent_divisions,
    _pick_preferred_division_label,
    parse_yachtscoring_scratch_sheet_html,
)
from src.tools.results import (
    PROJECT_ROOT,
    _normalize_class_key,
    load_results_from_directory,
    parse_results_csv_file,
    parse_results_html_file,
    parse_results_markdown_multi,
    parse_results_pdf_file,
    write_division_results_markdown,
)

MANUAL_CONFIG_FILENAME = "manual_config.json"
INGEST_STATE_FILENAME = ".manual_ingest_state.json"

DEFAULT_DOCUMENTS_SUBDIR = Path("input") / "documents"
DEFAULT_RESULTS_SUBDIR = Path("input") / "results"
DEFAULT_FLEET_SUBDIR = Path("input") / "fleet"

SUPPORTED_DOC_EXTENSIONS = {".pdf", ".md", ".txt", ".html", ".htm"}
SUPPORTED_RESULTS_EXTENSIONS = {".csv", ".tsv", ".html", ".htm", ".pdf", ".md"}
SUPPORTED_FLEET_EXTENSIONS = {".json", ".csv", ".tsv", ".html", ".htm"}


class DocumentOverride(BaseModel):
    """Optional manual title/category override for a specific document filename."""

    title: str | None = None
    category: DocumentCategory | None = None
    source_url: str | None = None


class ManualRegattaConfig(BaseModel):
    """Optional per-regatta manual provider configuration stored at regattas/<slug>/manual_config.json."""

    documents_dir: str | None = Field(
        default=None,
        description="Folder containing manually copied race documents (.pdf, .md, .txt, .html).",
    )
    results_dir: str | None = Field(
        default=None,
        description="Folder containing manually copied race results (.csv, .tsv, .html, .pdf, .md).",
    )
    fleet_dir: str | None = Field(
        default=None,
        description="Optional folder containing manual scratch sheet / entry list (.json, .csv, .html).",
    )
    event_url: str = Field(
        default="",
        description="Optional reference URL for the event/notice board (display only, never scraped).",
    )
    venue_name: str = Field(default="", description="Optional venue or host club name.")
    venue_address: str = Field(default="", description="Optional venue city/state/address.")
    description: str = Field(default="", description="Optional free-text event summary or notes.")
    notices: list[str] = Field(
        default_factory=list,
        description="Optional manual notice board highlights surfaced in overview.json.",
    )
    document_overrides: dict[str, DocumentOverride] = Field(
        default_factory=dict,
        description="Optional filename -> {title, category, source_url} overrides.",
    )


def load_manual_config(regatta_dir: Path) -> ManualRegattaConfig:
    """Load regattas/<slug>/manual_config.json if present, else return defaults."""
    config_path = regatta_dir / MANUAL_CONFIG_FILENAME
    if not config_path.exists():
        return ManualRegattaConfig()
    data = json.loads(config_path.read_text(encoding="utf-8"))
    return ManualRegattaConfig.model_validate(data)


def save_manual_config(config: ManualRegattaConfig, regatta_dir: Path) -> Path:
    """Persist ManualRegattaConfig to regattas/<slug>/manual_config.json."""
    regatta_dir.mkdir(parents=True, exist_ok=True)
    config_path = regatta_dir / MANUAL_CONFIG_FILENAME
    config_path.write_text(config.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return config_path


def _is_ignored_file(path: Path) -> bool:
    return not path.is_file() or path.name.startswith(".") or path.name.startswith("_")


def _list_supported_files(directory: Path, extensions: set[str]) -> list[Path]:
    if not directory.exists() or not directory.is_dir():
        return []
    return sorted(
        p
        for p in directory.iterdir()
        if not _is_ignored_file(p) and p.suffix.lower() in extensions
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_configured_path(raw_path: str, regatta_dir: Path) -> Path:
    p = Path(raw_path).expanduser()
    if p.is_absolute():
        return p
    under_regatta = regatta_dir / p
    if under_regatta.exists():
        return under_regatta
    under_project = PROJECT_ROOT / p
    if under_project.exists():
        return under_project
    return under_regatta


def resolve_manual_folders(
    regatta_dir: Path, config: ManualRegattaConfig | None = None
) -> dict[str, Path]:
    """Resolve effective documents_dir, results_dir, and fleet_dir for a manual regatta."""
    cfg = config or load_manual_config(regatta_dir)

    if cfg.documents_dir:
        docs_dir = _resolve_configured_path(cfg.documents_dir, regatta_dir)
    else:
        default_docs = regatta_dir / DEFAULT_DOCUMENTS_SUBDIR
        fallback_pdf = regatta_dir / "pdf"
        if _list_supported_files(default_docs, SUPPORTED_DOC_EXTENSIONS):
            docs_dir = default_docs
        elif _list_supported_files(fallback_pdf, SUPPORTED_DOC_EXTENSIONS):
            docs_dir = fallback_pdf
        else:
            docs_dir = default_docs

    if cfg.results_dir:
        results_dir = _resolve_configured_path(cfg.results_dir, regatta_dir)
    else:
        default_results = regatta_dir / DEFAULT_RESULTS_SUBDIR
        fallback_results = regatta_dir / "results"
        if _list_supported_files(default_results, SUPPORTED_RESULTS_EXTENSIONS):
            results_dir = default_results
        elif _list_supported_files(fallback_results, SUPPORTED_RESULTS_EXTENSIONS):
            results_dir = fallback_results
        else:
            results_dir = default_results

    if cfg.fleet_dir:
        fleet_dir = _resolve_configured_path(cfg.fleet_dir, regatta_dir)
    else:
        fleet_dir = regatta_dir / DEFAULT_FLEET_SUBDIR

    return {
        "documents_dir": docs_dir,
        "results_dir": results_dir,
        "fleet_dir": fleet_dir,
    }


def _load_ingest_state(regatta_dir: Path) -> dict[str, Any]:
    state_path = regatta_dir / INGEST_STATE_FILENAME
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_ingest_state(regatta_dir: Path, state: dict[str, Any]) -> None:
    regatta_dir.mkdir(parents=True, exist_ok=True)
    state_path = regatta_dir / INGEST_STATE_FILENAME
    state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except Exception:
        return a == b


def _parse_fleet_csv_file(
    csv_path: Path,
    regatta: RegattaInput,
) -> tuple[list[FleetDivisionEntries], list[str]]:
    """Parse a manual CSV/TSV scratch sheet into FleetDivisionEntries."""
    warnings: list[str] = []
    text = csv_path.read_text(encoding="utf-8-sig", errors="replace")
    if not text.strip():
        return [], [f"Fleet entry file '{csv_path.name}' is empty."]

    delimiter = "\t" if csv_path.suffix.lower() == ".tsv" else ","
    raw_rows = [
        row for row in csv.reader(text.splitlines(), delimiter=delimiter)
        if any(c.strip() for c in row)
    ]
    if len(raw_rows) < 2:
        return [], [f"Fleet entry file '{csv_path.name}' contains no entry rows."]

    headers = [h.strip().lower() for h in raw_rows[0]]
    col_map: dict[str, int] = {}
    for idx, h in enumerate(headers):
        if ("class" in h or "division" in h or "fleet" in h or h == "section") and "rating" not in h:
            col_map["division"] = idx
        elif "sail" in h:
            col_map["sail_number"] = idx
        elif "bow" in h:
            col_map.setdefault("bow_number", idx)
        elif "yacht name" in h or "boat name" in h or h in ("boat", "yacht"):
            col_map["boat_name"] = idx
        elif "owner" in h or "skipper" in h or "helm" in h:
            col_map["owner_skipper"] = idx
        elif "club" in h or "yc" == h:
            col_map["yacht_club"] = idx
        elif "home" in h or "port" in h or "hometown" in h or "city" in h:
            col_map["home_port"] = idx
        elif "type" in h or "make" in h or "model" in h:
            col_map["boat_type"] = idx
        elif "length" in h or "loa" in h:
            col_map["length"] = idx
        elif "rating" in h or "phrf" in h or "aph" in h or "orc" in h:
            col_map["rating"] = idx

    has_boat_type_values = (
        "boat_type" in col_map
        and any(
            col_map["boat_type"] < len(r) and r[col_map["boat_type"]].strip()
            for r in raw_rows[1:]
        )
    )
    if "division" not in col_map and has_boat_type_values:
        # Multi-class CSV with only a Boat Type column: keep under "All Entries" so
        # class filtering matches boat_type rather than mislabeling every boat as regatta.boat_class.
        default_div = "All Entries"
    else:
        default_div = regatta.boat_class or csv_path.stem.replace("_", " ").strip() or "All Entries"

    div_entries: dict[str, list[BoatEntry]] = {}
    div_labels: dict[str, str] = {}

    for row in raw_rows[1:]:
        def _get(key: str) -> str:
            i = col_map.get(key)
            return row[i].strip() if (i is not None and i < len(row)) else ""

        boat_name = _get("boat_name")
        sail_no = _get("sail_number") or _get("bow_number")
        skipper = _get("owner_skipper")
        if not (boat_name or sail_no or skipper):
            continue

        raw_div = _get("division")
        div_name = raw_div or default_div
        div_key = _normalize_class_key(div_name) or div_name.strip().lower()
        div_labels[div_key] = _pick_preferred_division_label(div_labels.get(div_key, ""), div_name)
        div_entries.setdefault(div_key, []).append(
            BoatEntry(
                sail_number=sail_no,
                boat_name=boat_name,
                owner_skipper=skipper,
                yacht_club=_get("yacht_club"),
                home_port=_get("home_port"),
                boat_type=_get("boat_type") or raw_div,
                length=_get("length"),
                rating=_get("rating"),
            )
        )

    divisions = [
        FleetDivisionEntries(division=div_labels[k], boats_count=len(entries), entries=entries)
        for k, entries in div_entries.items()
        if entries
    ]
    if not divisions:
        warnings.append(f"No boat entry rows could be parsed from '{csv_path.name}'.")
    return divisions, warnings


class ManualProvider(RegattaProvider):
    """Offline RegattaProvider that ingests manually copied race documents, results, and fleet files."""

    provider_name = "manual"

    def event_url(self, regatta: RegattaInput) -> str:
        if regatta.url:
            return regatta.url
        return f"manual://{regatta.regatta_id}"

    def _effective_event_url(self, regatta: RegattaInput, config: ManualRegattaConfig) -> str:
        if regatta.url:
            return regatta.url
        if config.event_url:
            return config.event_url
        return f"manual://{regatta.regatta_id}"

    def fetch_event_overview(
        self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False
    ) -> EventPageMetadata:
        config = load_manual_config(regatta_dir)
        folders = resolve_manual_folders(regatta_dir, config)
        docs_dir = folders["documents_dir"]
        url = self._effective_event_url(regatta, config)

        doc_files = _list_supported_files(docs_dir, SUPPORTED_DOC_EXTENSIONS)
        header_lines = [regatta.name]
        if config.venue_name:
            header_lines.append(f"Venue: {config.venue_name}")
        if config.venue_address:
            header_lines.append(f"Location: {config.venue_address}")
        if config.description:
            header_lines.append(config.description)
        if doc_files:
            header_lines.append("Documents: " + ", ".join(p.stem.replace("_", " ") for p in doc_files))

        meta = EventPageMetadata(
            provider=self.provider_name,
            regatta_id=regatta.regatta_id,
            event_url=url,
            page_title=regatta.name,
            raw_header_text="\n".join(header_lines)[:3000],
            notices=list(config.notices),
            scraped_at=datetime.now().astimezone().isoformat(),
            warnings=[],
        )
        regatta_dir.mkdir(parents=True, exist_ok=True)
        cache_path = regatta_dir / "overview.json"
        cache_path.write_text(meta.model_dump_json(indent=2), encoding="utf-8")
        return meta

    def ensure_documents(
        self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False
    ) -> RegattaExtractionResult:
        config = load_manual_config(regatta_dir)
        folders = resolve_manual_folders(regatta_dir, config)
        docs_dir = folders["documents_dir"]
        pdf_dir = regatta_dir / "pdf"
        md_dir = regatta_dir / "md"

        pdf_dir.mkdir(parents=True, exist_ok=True)
        md_dir.mkdir(parents=True, exist_ok=True)

        source_files = _list_supported_files(docs_dir, SUPPORTED_DOC_EXTENSIONS)
        state = _load_ingest_state(regatta_dir)
        prev_docs_state: dict[str, dict[str, Any]] = dict(state.get("documents", {}))
        new_docs_state: dict[str, dict[str, Any]] = {}

        result = RegattaExtractionResult(regatta=regatta)
        if not source_files:
            result.errors.append(
                f"No race documents found in manual documents folder '{docs_dir}'. "
                "Copy NOR, SI, Amendment, or Course Diagram PDF/MD/TXT/HTML files there and re-run."
            )
            write_regatta_manifest(
                result,
                regatta_dir,
                event_url=self._effective_event_url(regatta, config),
                source_label=f"Manual folder `{docs_dir}`",
            )
            return result

        same_as_pdf_dir = _same_path(docs_dir, pdf_dir)
        stem_counts: dict[str, int] = {}
        any_changed = refresh or not (regatta_dir / "index.md").exists()

        for src_file in source_files:
            override = config.document_overrides.get(src_file.name)
            title = (override.title if override and override.title else src_file.stem.replace("_", " ")).strip()
            category = (
                override.category
                if override and override.category
                else classify_document(title)
            )
            source_url = (
                override.source_url
                if override and override.source_url
                else (self._effective_event_url(regatta, config) if regatta.url or config.event_url else str(src_file))
            )

            base_stem = sanitize_filename(src_file.stem)
            count = stem_counts.get(base_stem, 0) + 1
            stem_counts[base_stem] = count
            safe_stem = base_stem if count == 1 else f"{base_stem}_{count}"

            digest = _sha256_file(src_file)
            prev_entry = prev_docs_state.get(src_file.name)
            md_target = md_dir / f"{safe_stem}.md"
            is_pdf = src_file.suffix.lower() == ".pdf"
            pdf_target = (src_file if same_as_pdf_dir else pdf_dir / f"{safe_stem}.pdf") if is_pdf else None

            can_reuse = (
                not refresh
                and prev_entry is not None
                and prev_entry.get("sha256") == digest
                and prev_entry.get("safe_stem") == safe_stem
                and prev_entry.get("title") == title
                and prev_entry.get("category") == category
                and prev_entry.get("source_url") == source_url
                and md_target.exists()
                and (not is_pdf or (pdf_target is not None and pdf_target.exists()))
            )

            doc = EventDocument(
                title=title,
                safe_stem=safe_stem,
                category=category,
                source_url=source_url,
                pdf_path=pdf_target,
                md_path=md_target if md_target.exists() else None,
            )

            warning: str | None = None
            if can_reuse:
                warning = prev_entry.get("warning")
            else:
                any_changed = True
                try:
                    if is_pdf:
                        assert pdf_target is not None
                        if not same_as_pdf_dir:
                            shutil.copy2(src_file, pdf_target)
                        doc.pdf_path = pdf_target
                        _, warning = convert_pdf_to_markdown(pdf_target, md_dir, regatta, doc)
                    else:
                        _, warning = convert_text_or_html_to_markdown(src_file, md_dir, regatta, doc)
                except Exception as exc:
                    err_msg = f"Failed processing manual document '{src_file.name}': {exc}"
                    result.errors.append(err_msg)
                    continue

            if warning:
                result.errors.append(warning)
            result.documents.append(doc)
            new_docs_state[src_file.name] = {
                "sha256": digest,
                "safe_stem": safe_stem,
                "md_file": doc.md_path.name if doc.md_path else "",
                "pdf_file": (doc.pdf_path.name if (doc.pdf_path and not same_as_pdf_dir) else ""),
                "title": title,
                "category": category,
                "source_url": source_url,
                "warning": warning,
            }

        # Prune stale generated files whose source document was removed from docs_dir
        active_md_files = {entry["md_file"] for entry in new_docs_state.values() if entry.get("md_file")}
        active_pdf_files = {entry["pdf_file"] for entry in new_docs_state.values() if entry.get("pdf_file")}
        for old_name, old_entry in prev_docs_state.items():
            if old_name not in new_docs_state:
                any_changed = True
                old_md = old_entry.get("md_file")
                if old_md and old_md not in active_md_files:
                    stale_md = md_dir / old_md
                    if stale_md.exists():
                        stale_md.unlink()
                old_pdf = old_entry.get("pdf_file")
                if old_pdf and not same_as_pdf_dir and old_pdf not in active_pdf_files:
                    stale_pdf = pdf_dir / old_pdf
                    if stale_pdf.exists():
                        stale_pdf.unlink()

        if any_changed:
            state["documents"] = new_docs_state
            _save_ingest_state(regatta_dir, state)
            write_regatta_manifest(
                result,
                regatta_dir,
                event_url=self._effective_event_url(regatta, config),
                source_label=f"Manual folder `{docs_dir}`",
            )

        return result

    def ensure_results(
        self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False
    ) -> ResultsExtractionResult:
        config = load_manual_config(regatta_dir)
        folders = resolve_manual_folders(regatta_dir, config)
        results_in_dir = folders["results_dir"]
        results_out_dir = regatta_dir / "results"
        results_out_dir.mkdir(parents=True, exist_ok=True)
        results_url = self._effective_event_url(regatta, config)

        same_as_out_dir = _same_path(results_in_dir, results_out_dir)
        state = _load_ingest_state(regatta_dir)
        prev_generated: set[str] = set(state.get("generated_result_files", []))
        prev_inputs: dict[str, str] = dict(state.get("results_inputs", {}))

        raw_files = _list_supported_files(results_in_dir, SUPPORTED_RESULTS_EXTENSIONS)
        if same_as_out_dir:
            # Exclude previously generated <id>_*.md files from being treated as new inputs
            # unless there are no non-generated files at all
            non_generated = [p for p in raw_files if p.name not in prev_generated]
            input_files = non_generated if non_generated else raw_files
        else:
            input_files = raw_files

        current_fingerprints = {p.name: _sha256_file(p) for p in input_files}
        existing_outputs = sorted(results_out_dir.glob(f"{sanitize_filename(regatta.regatta_id)}_*.md"))

        if (
            not refresh
            and current_fingerprints
            and current_fingerprints == prev_inputs
            and existing_outputs
        ):
            res = load_results_from_directory(
                regatta_id=regatta.regatta_id,
                results_dir=results_out_dir,
                provider=self.provider_name,
                results_url=results_url,
            )
            prev_warnings = state.get("results_warnings") or []
            if prev_warnings:
                res.warnings = list(prev_warnings) + res.warnings
            return res

        if not input_files:
            # Prune stale generated results if all input files were removed
            for old_file in prev_generated:
                stale_path = results_out_dir / old_file
                if stale_path.exists() and not same_as_out_dir:
                    stale_path.unlink()
            if prev_inputs or prev_generated:
                state["results_inputs"] = {}
                state["generated_result_files"] = []
                state["results_warnings"] = []
                _save_ingest_state(regatta_dir, state)
            return load_results_from_directory(
                regatta_id=regatta.regatta_id,
                results_dir=results_out_dir,
                provider=self.provider_name,
                results_url=results_url,
            )

        parse_warnings: list[str] = []
        new_generated: list[str] = []
        default_div = regatta.boat_class or ""

        for src_file in input_files:
            suffix = src_file.suffix.lower()
            try:
                if suffix in (".csv", ".tsv"):
                    divs, warns = parse_results_csv_file(
                        src_file, regatta_id=regatta.regatta_id, default_division=default_div
                    )
                elif suffix in (".html", ".htm"):
                    divs, warns = parse_results_html_file(
                        src_file, regatta_id=regatta.regatta_id, default_division=default_div
                    )
                elif suffix == ".pdf":
                    divs, warns = parse_results_pdf_file(
                        src_file, regatta_id=regatta.regatta_id, default_division=default_div
                    )
                else:
                    divs, warns = parse_results_markdown_multi(
                        src_file, regatta_id=regatta.regatta_id, default_division=default_div
                    )
            except Exception as exc:
                parse_warnings.append(f"Failed to parse manual results file '{src_file.name}': {exc}")
                continue

            parse_warnings.extend(warns)
            for div in divs:
                out_path = write_division_results_markdown(
                    regatta_id=regatta.regatta_id,
                    division=div.division,
                    headers=div.headers,
                    rows=div.rows,
                    results_dir=results_out_dir,
                )
                if out_path.name not in new_generated:
                    new_generated.append(out_path.name)

        # Remove previously generated files no longer produced
        input_names = {p.name for p in input_files}
        for old_file in prev_generated:
            if old_file not in new_generated and not (same_as_out_dir and old_file in input_names):
                stale_path = results_out_dir / old_file
                if stale_path.exists():
                    stale_path.unlink()

        state["results_inputs"] = current_fingerprints
        state["generated_result_files"] = sorted(new_generated)
        state["results_warnings"] = parse_warnings
        _save_ingest_state(regatta_dir, state)

        result = load_results_from_directory(
            regatta_id=regatta.regatta_id,
            results_dir=results_out_dir,
            provider=self.provider_name,
            results_url=results_url,
        )
        if parse_warnings:
            result.warnings = parse_warnings + result.warnings
        return result

    def ensure_fleet_entries(
        self, regatta: RegattaInput, regatta_dir: Path, refresh: bool = False
    ) -> FleetEntriesResult:
        config = load_manual_config(regatta_dir)
        folders = resolve_manual_folders(regatta_dir, config)
        fleet_dir = folders["fleet_dir"]
        cache_path = regatta_dir / "fleet_entries.json"
        scratch_url = self._effective_event_url(regatta, config)

        input_files = _list_supported_files(fleet_dir, SUPPORTED_FLEET_EXTENSIONS)
        state = _load_ingest_state(regatta_dir)
        prev_fleet_inputs: dict[str, str] = dict(state.get("fleet_inputs", {}))
        current_fingerprints = {p.name: _sha256_file(p) for p in input_files}

        if not input_files:
            if cache_path.exists():
                try:
                    cached = FleetEntriesResult.model_validate(
                        json.loads(cache_path.read_text(encoding="utf-8"))
                    )
                    if cached.divisions:
                        return cached
                except Exception:
                    pass
            return FleetEntriesResult(
                regatta_id=regatta.regatta_id,
                provider=self.provider_name,
                scratch_sheet_url=scratch_url,
                extracted_at=datetime.now().astimezone().isoformat(),
                warnings=[
                    f"No manual scratch sheet / fleet entry files found in '{fleet_dir}'."
                ],
            )

        if not refresh and current_fingerprints == prev_fleet_inputs and cache_path.exists():
            try:
                return FleetEntriesResult.model_validate(
                    json.loads(cache_path.read_text(encoding="utf-8"))
                )
            except Exception:
                pass

        all_divisions: list[FleetDivisionEntries] = []
        starting_seq: list[StartingSequenceEntry] = []
        warnings: list[str] = []

        for src_file in input_files:
            suffix = src_file.suffix.lower()
            try:
                if suffix == ".json":
                    loaded = FleetEntriesResult.model_validate(
                        json.loads(src_file.read_text(encoding="utf-8"))
                    )
                    all_divisions.extend(loaded.divisions)
                    starting_seq.extend(loaded.starting_sequence)
                    warnings.extend(loaded.warnings)
                elif suffix in (".html", ".htm"):
                    html = src_file.read_text(encoding="utf-8", errors="replace")
                    parsed = parse_yachtscoring_scratch_sheet_html(
                        html, regatta.regatta_id, scratch_url
                    )
                    all_divisions.extend(parsed.divisions)
                    starting_seq.extend(parsed.starting_sequence)
                    warnings.extend(parsed.warnings)
                else:
                    divs, warns = _parse_fleet_csv_file(src_file, regatta)
                    all_divisions.extend(divs)
                    warnings.extend(warns)
            except Exception as exc:
                warnings.append(f"Failed parsing manual fleet file '{src_file.name}': {exc}")

        result = FleetEntriesResult(
            regatta_id=regatta.regatta_id,
            provider=self.provider_name,
            scratch_sheet_url=scratch_url,
            extracted_at=datetime.now().astimezone().isoformat(),
            starting_sequence=starting_seq,
            divisions=_merge_equivalent_divisions(all_divisions),
            warnings=warnings,
        )
        regatta_dir.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        state["fleet_inputs"] = current_fingerprints
        _save_ingest_state(regatta_dir, state)
        return result
