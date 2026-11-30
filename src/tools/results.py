import csv
import importlib.util
import re
from datetime import datetime
from pathlib import Path
from types import ModuleType
from bs4 import BeautifulSoup
import pymupdf
import pymupdf4llm

from src.models.briefing import DivisionResultTable, ResultsExtractionResult
from src.models.regatta import sanitize_filename

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
RACE_EXTRACT_SCRIPT = PROJECT_ROOT / "working" / "get-results" / "race_extract.py"
YACHTSCORING_RESULTS_URL = "https://www.yachtscoring.com/event_results_cumulative.cfm?eID={event_id}"

_RACE_COLUMN_RE = re.compile(r"^R\s*(\d+)$", re.IGNORECASE)
_FLEX_RACE_COLUMN_RE = re.compile(r"^(?:race|r)[\s\-_#]*(\d+)$", re.IGNORECASE)
_THROWOUT_COLUMN_RE = re.compile(r"^(?:t[\s/]*o|throw[\s\-]*out|drop)$", re.IGNORECASE)
_DIVISION_COL_NAMES = {"division", "class", "fleet", "section", "class/division"}
_SKIP_SPAN_PREFIXES = ("Division:", "WNR ")
_RESULTS_HEADER_HINTS = (
    "pos", "rank", "place", "sail", "boat", "yacht", "skipper", "owner",
    "helm", "total", "net", "points", "pts", "r 1", "r1", "race 1",
)


def normalize_race_column_header(header: str) -> str:
    """Normalize common race column headers ('R1', 'Race 1', 'R-1') to 'R 1' and throwout headers ('T O', 'T/O') to 'TO'."""
    cleaned = " ".join(str(header or "").split()).strip()
    m = _FLEX_RACE_COLUMN_RE.match(cleaned)
    if m:
        return f"R {int(m.group(1))}"
    if _THROWOUT_COLUMN_RE.match(cleaned):
        return "TO"
    return cleaned


def _normalize_headers(raw_headers: list[str]) -> list[str]:
    headers: list[str] = []
    seen: dict[str, int] = {}
    for idx, raw in enumerate(raw_headers):
        h = normalize_race_column_header(raw)
        if not h:
            h = "Pos" if idx == 0 else f"Col_{idx}"
        count = seen.get(h, 0) + 1
        seen[h] = count
        headers.append(h if count == 1 else f"{h}_{count}")
    return headers


def _build_division_table(
    division: str,
    source_file: str,
    headers: list[str],
    rows: list[dict[str, str]],
) -> DivisionResultTable:
    race_cols = [h for h in headers if _RACE_COLUMN_RE.match(h)]
    races_completed = sum(
        1 for col in race_cols if any(row.get(col, "").strip() for row in rows)
    )
    return DivisionResultTable(
        division=division.strip() or "All Entries",
        source_file=source_file,
        headers=headers,
        rows=rows,
        boats_count=len(rows),
        races_completed=races_completed,
    )


def _derive_division_from_filename(path: Path, regatta_id: str = "", default_division: str = "") -> str:
    stem = path.stem.strip()
    if regatta_id:
        prefix = f"{sanitize_filename(regatta_id)}_"
        if stem.lower().startswith(prefix.lower()):
            stem = stem[len(prefix):]
        elif stem.lower().startswith(f"{regatta_id.lower()}_"):
            stem = stem[len(regatta_id) + 1:]
    cleaned = stem.replace("_", " ").strip()
    # Ignore generic filenames like "results" or "standings" if a default_division is known
    if default_division and cleaned.lower() in (
        "", "results", "standings", "cumulative", "scores", "race results", "cumulative results",
    ):
        return default_division
    return cleaned or default_division or "All Entries"


def write_division_results_markdown(
    regatta_id: str,
    division: str,
    headers: list[str],
    rows: list[dict[str, str]],
    results_dir: Path,
) -> Path:
    """Write a standardized <regatta_id>_<safe_division>.md table compatible with load_results_from_directory()."""
    results_dir.mkdir(parents=True, exist_ok=True)
    norm_headers = [normalize_race_column_header(h) for h in headers]

    def _esc(cell: str) -> str:
        return " ".join(str(cell or "").replace("|", "/").splitlines()).strip()

    md_lines = [
        f"# {division.strip() or 'All Entries'}",
        "",
        "| " + " | ".join(_esc(h) for h in norm_headers) + " |",
        "| " + " | ".join("---" for _ in norm_headers) + " |",
    ]
    for row in rows:
        cells = []
        for raw_h, norm_h in zip(headers, norm_headers):
            val = row.get(raw_h, row.get(norm_h, ""))
            cells.append(_esc(val))
        md_lines.append("| " + " | ".join(cells) + " |")
    md_lines.append("")

    filename = f"{sanitize_filename(regatta_id)}_{sanitize_filename(division)}.md"
    out_path = results_dir / filename
    out_path.write_text("\n".join(md_lines), encoding="utf-8")
    return out_path


def load_race_extract_module(script_path: Path = RACE_EXTRACT_SCRIPT) -> ModuleType:
    """Dynamically load working/get-results/race_extract.py as a reusable Python module."""
    if not script_path.exists():
        raise FileNotFoundError(f"race_extract.py not found at {script_path}")
    spec = importlib.util.spec_from_file_location("race_extract_tool", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load module spec from {script_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_results_markdown_file(md_path: Path) -> DivisionResultTable:
    """Parse a single division Markdown table generated by race_extract.py."""
    text = md_path.read_text(encoding="utf-8")
    lines = [line.strip() for line in text.splitlines() if line.strip()]

    division = md_path.stem
    headers: list[str] = []
    rows: list[dict[str, str]] = []

    table_lines: list[str] = []
    for line in lines:
        if line.startswith("# ") and division == md_path.stem:
            division = line[2:].strip()
        elif line.startswith("|") and line.endswith("|"):
            table_lines.append(line)

    if len(table_lines) >= 2:
        raw_headers = [cell.strip() for cell in table_lines[0].strip("|").split("|")]
        # Normalize empty first header (rank column in YachtScoring tables) and race headers
        headers = _normalize_headers(raw_headers)

        # Skip separator row (index 1)
        for data_line in table_lines[2:]:
            cells = [cell.strip() for cell in data_line.strip("|").split("|")]
            if len(cells) < len(headers):
                cells.extend([""] * (len(headers) - len(cells)))
            elif len(cells) > len(headers):
                cells = cells[: len(headers)]
            row_dict = dict(zip(headers, cells))
            rows.append(row_dict)

    return _build_division_table(division, md_path.name, headers, rows)


def parse_results_markdown_multi(
    md_path: Path,
    *,
    regatta_id: str = "",
    default_division: str = "",
) -> tuple[list[DivisionResultTable], list[str]]:
    """Parse a Markdown file containing one or more '# Division' pipe tables."""
    text = md_path.read_text(encoding="utf-8", errors="replace")
    divisions: list[DivisionResultTable] = []
    warnings: list[str] = []

    current_div = _derive_division_from_filename(md_path, regatta_id, default_division)
    current_table_lines: list[str] = []

    def _flush() -> None:
        nonlocal current_table_lines
        if len(current_table_lines) >= 3:
            raw_headers = [c.strip() for c in current_table_lines[0].strip("|").split("|")]
            headers = _normalize_headers(raw_headers)
            rows: list[dict[str, str]] = []
            for data_line in current_table_lines[2:]:
                cells = [c.strip() for c in data_line.strip("|").split("|")]
                if len(cells) < len(headers):
                    cells.extend([""] * (len(headers) - len(cells)))
                elif len(cells) > len(headers):
                    cells = cells[: len(headers)]
                if any(cells):
                    rows.append(dict(zip(headers, cells)))
            if rows:
                divisions.append(_build_division_table(current_div, md_path.name, headers, rows))
        current_table_lines = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            if current_table_lines:
                _flush()
            continue
        if line.startswith("#"):
            _flush()
            heading = line.lstrip("#").strip()
            if heading:
                current_div = heading
        elif line.startswith("|") and line.endswith("|"):
            current_table_lines.append(line)
        elif current_table_lines:
            _flush()
    _flush()

    if not divisions:
        warnings.append(f"No Markdown results table found in '{md_path.name}'.")
    return divisions, warnings


def parse_results_csv_file(
    csv_path: Path,
    *,
    regatta_id: str = "",
    default_division: str = "",
) -> tuple[list[DivisionResultTable], list[str]]:
    """Parse a CSV or TSV race results file into one or more DivisionResultTable objects."""
    warnings: list[str] = []
    text = csv_path.read_text(encoding="utf-8-sig", errors="replace")
    if not text.strip():
        return [], [f"Results CSV/TSV file '{csv_path.name}' is empty."]

    delimiter = "\t" if csv_path.suffix.lower() == ".tsv" else ","
    if delimiter == ",":
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t;")
            delimiter = dialect.delimiter
        except Exception:
            delimiter = ","

    raw_rows = [
        row for row in csv.reader(text.splitlines(), delimiter=delimiter)
        if any(cell.strip() for cell in row)
    ]
    if len(raw_rows) < 2:
        return [], [f"Results file '{csv_path.name}' has no data rows."]

    headers = _normalize_headers(raw_rows[0])
    div_col_idx: int | None = None
    for idx, h in enumerate(headers):
        if h.strip().lower() in _DIVISION_COL_NAMES:
            div_col_idx = idx
            break

    fallback_div = _derive_division_from_filename(csv_path, regatta_id, default_division)
    grouped: dict[str, list[dict[str, str]]] = {}

    for raw_row in raw_rows[1:]:
        cells = [c.strip() for c in raw_row]
        if len(cells) < len(headers):
            cells.extend([""] * (len(headers) - len(cells)))
        elif len(cells) > len(headers):
            cells = cells[: len(headers)]
        row_dict = dict(zip(headers, cells))

        div_name = fallback_div
        if div_col_idx is not None:
            cand = cells[div_col_idx].strip()
            if cand:
                div_name = cand
        grouped.setdefault(div_name, []).append(row_dict)

    divisions = [
        _build_division_table(div_name, csv_path.name, headers, rows)
        for div_name, rows in grouped.items()
        if rows
    ]
    return divisions, warnings


def _looks_like_results_header(headers: list[str]) -> bool:
    joined = " ".join(h.lower() for h in headers)
    hits = sum(1 for kw in _RESULTS_HEADER_HINTS if kw in joined)
    has_race_col = any(_RACE_COLUMN_RE.match(h) for h in headers)
    return has_race_col or hits >= 2


def parse_results_html_file(
    html_path: Path,
    *,
    regatta_id: str = "",
    default_division: str = "",
) -> tuple[list[DivisionResultTable], list[str]]:
    """Parse a saved HTML results page (YachtScoring, Sailwave, or generic club HTML tables)."""
    html = html_path.read_text(encoding="utf-8", errors="replace")
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.find_all("table")
    warnings: list[str] = []
    if not tables:
        return [], [f"No HTML tables found in results file '{html_path.name}'."]

    fallback_div = _derive_division_from_filename(html_path, regatta_id, default_division)
    divisions: list[DivisionResultTable] = []

    # Check if the first table is a YachtScoring single-table multi-division table
    first_rows = tables[0].find_all("tr")
    if first_rows:
        first_cells = first_rows[0].find_all(["th", "td"])
        if len(first_cells) > 1:
            col_headers = _normalize_headers([c.get_text(" ", strip=True) for c in first_cells])
            span_rows = [
                r for r in first_rows[1:]
                if len(r.find_all(["th", "td"])) == 1
                and r.get_text(" ", strip=True)
                and not any(r.get_text(" ", strip=True).startswith(p) for p in _SKIP_SPAN_PREFIXES)
            ]
            if span_rows and _looks_like_results_header(col_headers):
                current_div: str | None = None
                div_rows: dict[str, list[dict[str, str]]] = {}
                for row in first_rows[1:]:
                    cells = row.find_all(["th", "td"])
                    if not cells:
                        continue
                    if len(cells) == 1:
                        label = cells[0].get_text(" ", strip=True)
                        if any(label.startswith(p) for p in _SKIP_SPAN_PREFIXES) or not label:
                            continue
                        current_div = label
                        div_rows.setdefault(current_div, [])
                    elif current_div is not None:
                        vals = [c.get_text(" ", strip=True) for c in cells]
                        if len(vals) < len(col_headers):
                            vals.extend([""] * (len(col_headers) - len(vals)))
                        elif len(vals) > len(col_headers):
                            vals = vals[: len(col_headers)]
                        div_rows[current_div].append(dict(zip(col_headers, vals)))
                for d_name, d_rows in div_rows.items():
                    if d_rows:
                        divisions.append(_build_division_table(d_name, html_path.name, col_headers, d_rows))
                if divisions:
                    return divisions, warnings

    # Generic / Sailwave multi-table parsing
    seen_div_names: dict[str, int] = {}
    for table in tables:
        tr_list = table.find_all("tr")
        if len(tr_list) < 2:
            continue
        header_cells = tr_list[0].find_all(["th", "td"])
        if len(header_cells) < 3:
            continue
        headers = _normalize_headers([c.get_text(" ", strip=True) for c in header_cells])
        if not _looks_like_results_header(headers):
            continue

        rows: list[dict[str, str]] = []
        for tr in tr_list[1:]:
            cells = tr.find_all(["th", "td"])
            if len(cells) < 2:
                continue
            vals = [c.get_text(" ", strip=True) for c in cells]
            if not any(vals):
                continue
            if len(vals) < len(headers):
                vals.extend([""] * (len(headers) - len(vals)))
            elif len(vals) > len(headers):
                vals = vals[: len(headers)]
            rows.append(dict(zip(headers, vals)))

        if not rows:
            continue

        div_label = ""
        caption = table.find("caption")
        if caption and caption.get_text(" ", strip=True):
            div_label = caption.get_text(" ", strip=True)
        else:
            prev_heading = table.find_previous(["h1", "h2", "h3", "h4"])
            if prev_heading and prev_heading.get_text(" ", strip=True):
                div_label = prev_heading.get_text(" ", strip=True)
        if not div_label:
            div_label = fallback_div

        count = seen_div_names.get(div_label, 0) + 1
        seen_div_names[div_label] = count
        final_div = div_label if count == 1 else f"{div_label} {count}"
        divisions.append(_build_division_table(final_div, html_path.name, headers, rows))

    if not divisions:
        warnings.append(f"No standings tables could be parsed from HTML file '{html_path.name}'.")
    return divisions, warnings


def parse_results_pdf_file(
    pdf_path: Path,
    *,
    regatta_id: str = "",
    default_division: str = "",
) -> tuple[list[DivisionResultTable], list[str]]:
    """Extract tabular race results from a PDF using PyMuPDF table detection (with Markdown fallback)."""
    warnings: list[str] = []
    fallback_div = _derive_division_from_filename(pdf_path, regatta_id, default_division)
    divisions: list[DivisionResultTable] = []

    try:
        doc = pymupdf.open(str(pdf_path))
    except Exception as exc:
        return [], [f"Could not open results PDF '{pdf_path.name}': {exc}"]

    all_headers: list[str] | None = None
    accumulated_rows: list[dict[str, str]] = []
    try:
        for page in doc:
            finder = page.find_tables()
            for tbl in getattr(finder, "tables", []):
                extracted = tbl.extract() or []
                clean_rows = [
                    [" ".join(str(cell or "").split()).strip() for cell in r]
                    for r in extracted
                    if any(str(cell or "").strip() for cell in r)
                ]
                if not clean_rows:
                    continue
                cand_headers = _normalize_headers(clean_rows[0])
                if all_headers is None:
                    if len(clean_rows) >= 2 and _looks_like_results_header(cand_headers):
                        all_headers = cand_headers
                        data_slice = clean_rows[1:]
                    else:
                        continue
                elif cand_headers == all_headers:
                    data_slice = clean_rows[1:]
                elif len(clean_rows[0]) == len(all_headers) and not _looks_like_results_header(cand_headers):
                    data_slice = clean_rows
                else:
                    # Start of a new distinct table -> flush previous
                    if all_headers and accumulated_rows:
                        divisions.append(
                            _build_division_table(fallback_div, pdf_path.name, all_headers, accumulated_rows)
                        )
                    if len(clean_rows) >= 2 and _looks_like_results_header(cand_headers):
                        all_headers = cand_headers
                        accumulated_rows = []
                        data_slice = clean_rows[1:]
                    else:
                        all_headers = None
                        accumulated_rows = []
                        continue

                for row in data_slice:
                    vals = list(row)
                    if len(vals) < len(all_headers):
                        vals.extend([""] * (len(all_headers) - len(vals)))
                    elif len(vals) > len(all_headers):
                        vals = vals[: len(all_headers)]
                    accumulated_rows.append(dict(zip(all_headers, vals)))
    finally:
        doc.close()

    if all_headers and accumulated_rows:
        div_name = fallback_div if not divisions else f"{fallback_div} {len(divisions) + 1}"
        divisions.append(_build_division_table(div_name, pdf_path.name, all_headers, accumulated_rows))

    if divisions:
        return divisions, warnings

    # Fallback: check pymupdf4llm Markdown output for pipe tables
    try:
        md_text = pymupdf4llm.to_markdown(str(pdf_path))
        table_lines = [
            line.strip() for line in md_text.splitlines()
            if line.strip().startswith("|") and line.strip().endswith("|")
        ]
        if len(table_lines) >= 3:
            raw_headers = [c.strip() for c in table_lines[0].strip("|").split("|")]
            headers = _normalize_headers(raw_headers)
            if _looks_like_results_header(headers):
                rows: list[dict[str, str]] = []
                for data_line in table_lines[2:]:
                    if set(data_line.replace("|", "").replace("-", "").replace(":", "").strip()) == set():
                        continue
                    cells = [c.strip() for c in data_line.strip("|").split("|")]
                    if len(cells) < len(headers):
                        cells.extend([""] * (len(headers) - len(cells)))
                    elif len(cells) > len(headers):
                        cells = cells[: len(headers)]
                    if any(cells):
                        rows.append(dict(zip(headers, cells)))
                if rows:
                    divisions.append(_build_division_table(fallback_div, pdf_path.name, headers, rows))
    except Exception:
        pass

    if not divisions:
        warnings.append(
            f"No standings table could be extracted from results PDF '{pdf_path.name}' "
            "(PDF may be scanned or non-tabular; try exporting results as CSV, HTML, or Markdown)."
        )
    return divisions, warnings


def load_results_from_directory(
    regatta_id: str,
    results_dir: Path,
    provider: str = "yachtscoring",
    results_url: str = "",
) -> ResultsExtractionResult:
    """Parse all <regatta_id>_*.md division result files in results_dir."""
    divisions: list[DivisionResultTable] = []
    warnings: list[str] = []

    if results_dir.exists():
        safe_id = sanitize_filename(regatta_id)
        seen_paths: set[Path] = set()
        for pat in (f"{regatta_id}_*.md", f"{safe_id}_*.md"):
            for md_file in sorted(results_dir.glob(pat)):
                if md_file in seen_paths:
                    continue
                seen_paths.add(md_file)
                try:
                    divisions.append(parse_results_markdown_file(md_file))
                except Exception as exc:
                    warnings.append(f"Failed to parse results file {md_file.name}: {exc}")

    if not divisions:
        warnings.append(
            f"No posted race results found for regatta {regatta_id} in {results_dir}."
        )

    return ResultsExtractionResult(
        regatta_id=regatta_id,
        provider=provider,
        results_url=results_url,
        extracted_at=datetime.now().astimezone().isoformat(),
        divisions=divisions,
        warnings=warnings,
    )


def find_saved_results_html_files(results_dir: Path) -> list[Path]:
    """Return browser-saved HTML result files in `results_dir` (newest first), ignoring `*_debug.html`."""
    if not results_dir.exists() or not results_dir.is_dir():
        return []
    candidates: list[Path] = []
    for path in results_dir.iterdir():
        if not path.is_file():
            continue
        if path.suffix.lower() not in (".html", ".htm"):
            continue
        if path.name.lower().endswith("_debug.html"):
            continue
        candidates.append(path)
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return candidates


def extract_yachtscoring_results_from_html(
    regatta_id: str,
    results_dir: Path,
    refresh: bool = False,
    fallback_dirs: list[Path] | None = None,
) -> ResultsExtractionResult:
    """Process a browser-saved YachtScoring cumulative results HTML file in `results_dir`.

    Never launches Playwright or scrapes YachtScoring over the network.
    - When one or more saved `.html`/`.htm` files (excluding `*_debug.html`) exist in `results_dir`,
      parses the newest HTML file whenever `refresh=True`, no `<regatta_id>_*.md` exists yet, or
      the HTML file is newer than the cached `<regatta_id>_*.md` files, and writes fresh
      `<regatta_id>_<Division>.md` tables.
    - When no saved HTML file is present, falls back to existing `<regatta_id>_*.md` files in
      `results_dir` (or `fallback_dirs` when `refresh=False`).
    """
    results_url = YACHTSCORING_RESULTS_URL.format(event_id=regatta_id)
    results_dir.mkdir(parents=True, exist_ok=True)

    safe_id = sanitize_filename(regatta_id)
    existing_mds = sorted(
        set(results_dir.glob(f"{regatta_id}_*.md")) | set(results_dir.glob(f"{safe_id}_*.md"))
    )
    html_files = find_saved_results_html_files(results_dir)

    if html_files:
        newest_html = html_files[0]
        newest_html_mtime = newest_html.stat().st_mtime
        oldest_md_mtime = min((p.stat().st_mtime for p in existing_mds), default=0.0)
        needs_parse = refresh or (not existing_mds) or (newest_html_mtime > oldest_md_mtime)

        if needs_parse:
            parsed_divisions, parse_warnings = parse_results_html_file(
                newest_html,
                regatta_id=regatta_id,
            )
            if parsed_divisions:
                for old_md in existing_mds:
                    try:
                        old_md.unlink()
                    except OSError:
                        pass
                for div in parsed_divisions:
                    write_division_results_markdown(
                        regatta_id=regatta_id,
                        division=div.division,
                        headers=div.headers,
                        rows=div.rows,
                        results_dir=results_dir,
                    )
                result = load_results_from_directory(
                    regatta_id=regatta_id,
                    results_dir=results_dir,
                    provider="yachtscoring",
                    results_url=f"saved HTML: {newest_html.name}",
                )
                if parse_warnings:
                    result.warnings = parse_warnings + result.warnings
                return result

            # Parsing the saved HTML found no tables — report clearly and fall back if MDs exist
            result = load_results_from_directory(
                regatta_id=regatta_id,
                results_dir=results_dir,
                provider="yachtscoring",
                results_url=f"saved HTML: {newest_html.name}",
            )
            result.warnings = parse_warnings + result.warnings
            return result

        return load_results_from_directory(
            regatta_id=regatta_id,
            results_dir=results_dir,
            provider="yachtscoring",
            results_url=f"saved HTML: {newest_html.name}",
        )

    if existing_mds:
        return load_results_from_directory(
            regatta_id=regatta_id,
            results_dir=results_dir,
            provider="yachtscoring",
            results_url=results_url,
        )

    if not refresh and fallback_dirs:
        for alt_dir in fallback_dirs:
            if alt_dir.exists() and list(alt_dir.glob(f"{regatta_id}_*.md")):
                return load_results_from_directory(
                    regatta_id=regatta_id,
                    results_dir=alt_dir,
                    provider="yachtscoring",
                    results_url=results_url,
                )

    return ResultsExtractionResult(
        regatta_id=regatta_id,
        provider="yachtscoring",
        results_url=results_url,
        extracted_at=datetime.now().astimezone().isoformat(),
        divisions=[],
        warnings=[
            f"No saved YachtScoring results HTML found in {results_dir}. "
            f"Open {results_url} in your browser, save the page as HTML into {results_dir}, and re-run."
        ],
    )


def run_yachtscoring_race_extract(
    regatta_id: str,
    results_dir: Path,
    refresh: bool = False,
    fallback_dirs: list[Path] | None = None,
) -> ResultsExtractionResult:
    """Backwards-compatible alias for `extract_yachtscoring_results_from_html` (local HTML processing, no scraping)."""
    return extract_yachtscoring_results_from_html(
        regatta_id=regatta_id,
        results_dir=results_dir,
        refresh=refresh,
        fallback_dirs=fallback_dirs,
    )


def _normalize_class_key(value: str) -> str:
    """Normalize a class/division name for resilient matching (e.g. 'j/105' == 'J 105' == 'J105')."""
    return re.sub(r"[\s/\-_]+", "", value.strip().lower())


def _race_column_number(header: str) -> int | None:
    m = _RACE_COLUMN_RE.match(header.strip())
    return int(m.group(1)) if m else None


def _slice_division_to_max_races(
    div: DivisionResultTable,
    max_races: int,
) -> tuple[list[str], list[dict[str, str]], int, bool]:
    """Strip race columns beyond max_races so later days cannot leak into earlier briefings.

    If future races were stripped, also omits full-series 'Total'/'TO'/'Pos' columns that
    reflect later races so the LLM computes standings strictly from the allowed race columns.
    """
    if div.races_completed <= max_races:
        return div.headers, div.rows, div.races_completed, False

    future_race_cols = {
        h for h in div.headers
        if (num := _race_column_number(h)) is not None and num > max_races
    }
    stale_aggregate_cols = {
        h for h in div.headers
        if re.sub(r"[\s/\-_]+", "", h.strip().lower()) in ("pos", "total", "to", "throwout", "drop", "net", "points")
    }
    drop_cols = future_race_cols | stale_aggregate_cols

    kept_headers = [h for h in div.headers if h not in drop_cols]
    sliced_rows = [
        {k: v for k, v in row.items() if k not in drop_cols}
        for row in div.rows
    ]
    kept_race_cols = [h for h in kept_headers if _race_column_number(h) is not None]
    races_completed = sum(
        1 for col in kept_race_cols if any(row.get(col, "").strip() for row in sliced_rows)
    )
    return kept_headers, sliced_rows, races_completed, True


def filter_results_for_briefing(
    results: ResultsExtractionResult,
    division_filter: str | None = None,
    boat_name: str | None = None,
    max_rows_per_division: int = 12,
    max_races: int | None = None,
    through_day: int | None = None,
) -> dict:
    """Return a clean, compact, LLM-friendly summary dict of race results."""
    divisions = results.divisions
    warnings = list(results.warnings)
    if division_filter:
        needle_raw = division_filter.strip().lower()
        needle_norm = _normalize_class_key(division_filter)
        matched = [
            d for d in divisions
            if needle_raw in d.division.lower() or needle_norm in _normalize_class_key(d.division)
        ]
        if matched:
            divisions = matched
        else:
            divisions = []
            warnings.append(
                f"No results division matched boat_class '{division_filter}'. "
                f"Available divisions: {', '.join(d.division for d in results.divisions) or 'none'}."
            )

    serialized_divisions = []
    any_sliced = False
    for div in divisions:
        if max_races is not None:
            headers, rows, races_completed, was_sliced = _slice_division_to_max_races(div, max_races)
            any_sliced = any_sliced or was_sliced
        else:
            headers, rows, races_completed, was_sliced = div.headers, div.rows, div.races_completed, False

        top_rows = rows[:max_rows_per_division]
        highlighted_rows = []
        if boat_name:
            b_needle = boat_name.strip().lower()
            for row in rows:
                if any(b_needle in val.lower() for val in row.values()):
                    highlighted_rows.append(row)

        serialized_divisions.append(
            {
                "division": div.division,
                "boats_count": div.boats_count,
                "races_completed": races_completed,
                "sliced_to_max_races": max_races if was_sliced else None,
                "headers": headers,
                "top_standings": top_rows,
                "highlighted_boat_rows": highlighted_rows,
            }
        )

    if any_sliced and max_races is not None:
        day_label = f"Day {through_day}" if through_day else f"R 1..R {max_races}"
        warnings.append(
            f"Cumulative results contained races beyond {day_label}; "
            f"stripped race columns after R {max_races} and full-series totals to prevent future-day leakage."
        )

    return {
        "regatta_id": results.regatta_id,
        "provider": results.provider,
        "results_url": results.results_url,
        "extracted_at": results.extracted_at,
        "division_filter": division_filter,
        "results_through_day": through_day,
        "max_races_cap": max_races,
        "total_divisions": len(results.divisions),
        "divisions_returned": len(serialized_divisions),
        "divisions": serialized_divisions,
        "warnings": warnings,
    }
