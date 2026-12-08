import csv
import importlib.util
import re
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any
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


_SCORE_NUMBER_RE = re.compile(r"(\d+(?:\.\d+)?)")
_STATUS_CODE_RE = re.compile(
    r"\b(DNF|DNC|DNS|OCS|UFD|BFD|DSQ|DNE|DGM|RET|RAF|SCP|ZFP|TLE|RDG|DPI|STP)\b",
    re.IGNORECASE,
)


def _find_header_key(headers: list[str], candidates: tuple[str, ...]) -> str | None:
    lower_map = {re.sub(r"[\s/\-_#]+", "", h.strip().lower()): h for h in headers}
    for cand in candidates:
        norm = re.sub(r"[\s/\-_#]+", "", cand.lower())
        if norm in lower_map:
            return lower_map[norm]
    for h in headers:
        hl = h.strip().lower()
        for cand in candidates:
            if cand.lower() in hl:
                return h
    return None


def _parse_race_score(cell: str) -> tuple[float | None, str, bool]:
    """Parse a race result cell like '15.0/ DNF' or '[12.0]' into (points, status_code, is_bracketed)."""
    raw = str(cell or "").strip()
    if not raw:
        return None, "", False
    is_bracketed = (raw.startswith("[") and raw.endswith("]")) or (raw.startswith("(") and raw.endswith(")"))
    num_m = _SCORE_NUMBER_RE.search(raw)
    pts = float(num_m.group(1)) if num_m else None
    status_m = _STATUS_CODE_RE.search(raw)
    status = status_m.group(1).upper() if status_m else ""
    return pts, status, is_bracketed


def _parse_float_safe(cell: str) -> float | None:
    raw = str(cell or "").strip()
    if not raw:
        return None
    m = _SCORE_NUMBER_RE.search(raw)
    return float(m.group(1)) if m else None


def _parse_pos_int(cell: str, fallback: int) -> int:
    raw = str(cell or "").strip()
    m = re.match(r"^(\d+)", raw)
    return int(m.group(1)) if m else fallback


def _match_prior_races_for_division(
    division_name: str,
    prior_map: dict[str, int] | None,
    default_prior: int | None = None,
) -> int | None:
    if prior_map:
        div_norm = _normalize_class_key(division_name)
        for k, val in prior_map.items():
            if k.strip().lower() == division_name.strip().lower() or _normalize_class_key(k) == div_norm:
                return int(val)
    return default_prior


def compute_division_race_analytics(
    headers: list[str],
    rows: list[dict[str, str]],
    races_completed: int,
    *,
    boat_name: str | None = None,
    prior_races_completed: int | None = None,
) -> dict[str, Any]:
    """Deterministically compute per-race standings progression, throwout impact, and competitor watch candidates.

    Powers both:
    - end_of_day Standings & Race Results Recap (race-by-race impact & boat-specific day impact)
    - pre_day Strategic Considerations (boats to watch on the water: leaders, nearby rivals, in-form movers)
    """
    race_cols_with_num = sorted(
        [(num, h) for h in headers if (num := _race_column_number(h)) is not None],
        key=lambda item: item[0],
    )
    completed_race_cols = [
        (num, h)
        for num, h in race_cols_with_num
        if any(str(row.get(h, "")).strip() for row in rows)
    ]
    completed_nums = [num for num, _ in completed_race_cols]

    if not rows or not completed_race_cols:
        return {
            "completed_race_numbers": completed_nums,
            "today_race_numbers": None,
            "today_races_source": "unknown",
            "throwout_active": False,
            "race_progression": [],
            "target_boat_day_summary": None,
            "boats_to_watch_candidates": {
                "leaders": [],
                "nearby_rivals": [],
                "in_form_movers": [],
            },
        }

    pos_key = _find_header_key(headers, ("Pos", "Rank", "Place", "Pl"))
    boat_key = _find_header_key(headers, ("Boat Name", "Yacht Name", "Boat", "Yacht", "Entry"))
    sail_key = _find_header_key(headers, ("Sail Number", "Sail No", "Sail #", "Sail"))
    skipper_key = _find_header_key(headers, ("Owner/Skipper", "Skipper", "Helm", "Owner"))
    total_key = _find_header_key(headers, ("Total", "Net", "Nett", "Points", "Pts"))
    to_key = _find_header_key(headers, ("TO", "Throwout", "Drop"))

    # Parse every boat entry once
    boats: list[dict[str, Any]] = []
    any_throwout = False
    for idx, row in enumerate(rows):
        b_name = str(row.get(boat_key, "") if boat_key else "").strip()
        sail = str(row.get(sail_key, "") if sail_key else "").strip()
        skipper = str(row.get(skipper_key, "") if skipper_key else "").strip()
        display_name = b_name or sail or skipper or f"Boat #{idx + 1}"
        official_pos = _parse_pos_int(row.get(pos_key, "") if pos_key else "", idx + 1)

        scores: dict[int, float | None] = {}
        statuses: dict[int, str] = {}
        raw_cells: dict[int, str] = {}
        bracketed_race_num: int | None = None
        for r_num, col in completed_race_cols:
            raw_val = str(row.get(col, "")).strip()
            pts, status, is_br = _parse_race_score(raw_val)
            scores[r_num] = pts
            statuses[r_num] = status
            raw_cells[r_num] = raw_val
            if is_br and bracketed_race_num is None:
                bracketed_race_num = r_num

        numeric_scores = [v for v in scores.values() if v is not None]
        gross_total = round(sum(numeric_scores), 2) if numeric_scores else 0.0
        parsed_total = _parse_float_safe(row.get(total_key, "")) if total_key else None
        net_total = round(parsed_total, 2) if parsed_total is not None else gross_total

        to_val = _parse_float_safe(row.get(to_key, "")) if to_key else None
        dropped_race_num: int | None = bracketed_race_num
        dropped_score: float | None = None
        if dropped_race_num is not None:
            dropped_score = scores.get(dropped_race_num)
            any_throwout = True
        elif to_val is not None and to_val > 0:
            dropped_score = round(to_val, 2)
            any_throwout = True
            # Match dropped score back to a specific race (prefer penalty/DNF/DNC or latest race)
            matching_races = [
                r_num
                for r_num, pts in scores.items()
                if pts is not None and abs(pts - dropped_score) < 1e-6
            ]
            if matching_races:
                penalty_matches = [r_num for r_num in matching_races if statuses.get(r_num)]
                dropped_race_num = penalty_matches[-1] if penalty_matches else matching_races[-1]
        elif parsed_total is not None and gross_total > parsed_total + 1e-6:
            diff = round(gross_total - parsed_total, 2)
            dropped_score = diff
            any_throwout = True
            matching_races = [
                r_num
                for r_num, pts in scores.items()
                if pts is not None and abs(pts - diff) < 1e-6
            ]
            if matching_races:
                dropped_race_num = matching_races[-1]

        dropped_status = statuses.get(dropped_race_num, "") if dropped_race_num is not None else ""
        throwout_burned = bool(
            dropped_score is not None
            and (bool(dropped_status) or dropped_score >= max(8.0, len(rows) * 0.5))
        )

        boats.append(
            {
                "row_index": idx,
                "official_pos": official_pos,
                "boat_name": display_name,
                "sail_number": sail,
                "skipper": skipper,
                "scores": scores,
                "statuses": statuses,
                "raw_cells": raw_cells,
                "gross_total": gross_total,
                "net_total": net_total,
                "dropped_score": dropped_score,
                "dropped_race_num": dropped_race_num,
                "dropped_race_label": f"Race {dropped_race_num}" if dropped_race_num is not None else None,
                "dropped_status": dropped_status,
                "throwout_burned": throwout_burned,
            }
        )

    # Identify target boat index (if requested)
    target_idx: int | None = None
    if boat_name:
        b_needle = boat_name.strip().lower()
        for idx, row in enumerate(rows):
            if any(b_needle in str(val).lower() for val in row.values()):
                target_idx = idx
                break

    # Determine which races were sailed on this day
    today_race_numbers: list[int] | None = None
    today_races_source = "unknown"
    if prior_races_completed is not None and 0 <= prior_races_completed < len(completed_nums):
        today_race_numbers = completed_nums[prior_races_completed:]
        today_races_source = "day_1" if prior_races_completed == 0 else "prior_briefing"

    # Compute race-by-race cumulative gross progression
    race_progression: list[dict[str, Any]] = []
    prev_ranks: dict[int, int] = {}
    cum_scores_by_boat: dict[int, list[float]] = {b["row_index"]: [] for b in boats}
    entering_snapshot: dict[int, tuple[int, float]] = {}

    for step_idx, (r_num, _col) in enumerate(completed_race_cols):
        for b in boats:
            pts = b["scores"].get(r_num)
            if pts is not None:
                cum_scores_by_boat[b["row_index"]].append(pts)

        # Rank boats after race r_num by cumulative gross points (RRS A8.1 tiebreak: sorted finishes ascending)
        ranked_after = sorted(
            boats,
            key=lambda b: (
                round(sum(cum_scores_by_boat[b["row_index"]]), 4),
                sorted(cum_scores_by_boat[b["row_index"]]),
                b["official_pos"],
            ),
        )
        curr_ranks: dict[int, int] = {}
        curr_totals: dict[int, float] = {}
        for pos_1based, b in enumerate(ranked_after, start=1):
            curr_ranks[b["row_index"]] = pos_1based
            curr_totals[b["row_index"]] = round(sum(cum_scores_by_boat[b["row_index"]]), 2)

        if prior_races_completed is not None and (step_idx + 1) == prior_races_completed:
            entering_snapshot = {
                b["row_index"]: (curr_ranks[b["row_index"]], curr_totals[b["row_index"]])
                for b in boats
            }

        # Race podium (top 3 finishers in this specific race)
        race_finishers = [b for b in boats if b["scores"].get(r_num) is not None]
        race_finishers.sort(key=lambda b: (b["scores"][r_num], b["official_pos"]))
        podium = [
            {
                "finish": b["raw_cells"][r_num],
                "points": b["scores"][r_num],
                "boat_name": b["boat_name"],
                "skipper": b["skipper"],
            }
            for b in race_finishers[:3]
        ]

        # Notable penalties/non-finishes among top 8 overall or target boat
        notable_penalties = [
            {
                "boat_name": b["boat_name"],
                "finish": b["raw_cells"][r_num],
                "status": b["statuses"][r_num],
                "official_pos": b["official_pos"],
            }
            for b in boats
            if b["statuses"].get(r_num) and (b["official_pos"] <= 8 or b["row_index"] == target_idx)
        ]

        # Standings snapshot after this race (top 5 gross)
        standings_after_gross = [
            {
                "gross_rank": curr_ranks[b["row_index"]],
                "boat_name": b["boat_name"],
                "race_finish": b["raw_cells"][r_num],
                "cum_gross_points": curr_totals[b["row_index"]],
                "rank_delta": (
                    prev_ranks[b["row_index"]] - curr_ranks[b["row_index"]]
                    if b["row_index"] in prev_ranks
                    else None
                ),
            }
            for b in ranked_after[:5]
        ]

        # Notable climbers and sliders (rank delta >= 2 or <= -2)
        notable_movers: list[dict[str, Any]] = []
        if prev_ranks:
            deltas = [
                (prev_ranks[b["row_index"]] - curr_ranks[b["row_index"]], b)
                for b in boats
                if b["row_index"] in prev_ranks
            ]
            climbers = sorted([d for d in deltas if d[0] >= 2], key=lambda x: (-x[0], curr_ranks[x[1]["row_index"]]))
            sliders = sorted([d for d in deltas if d[0] <= -2], key=lambda x: (x[0], curr_ranks[x[1]["row_index"]]))
            for delta, b in climbers[:2] + sliders[:2]:
                notable_movers.append(
                    {
                        "boat_name": b["boat_name"],
                        "race_finish": b["raw_cells"][r_num],
                        "rank_before": prev_ranks[b["row_index"]],
                        "rank_after": curr_ranks[b["row_index"]],
                        "rank_delta": delta,
                    }
                )

        # Target boat progression & nearby rivals' finishes for this race
        target_boat_race: dict[str, Any] | None = None
        nearby_rival_race_results: list[dict[str, Any]] = []
        if target_idx is not None:
            tb = boats[target_idx]
            r_before = prev_ranks.get(target_idx)
            r_after = curr_ranks[target_idx]
            target_boat_race = {
                "boat_name": tb["boat_name"],
                "race_label": f"Race {r_num}",
                "finish_raw": tb["raw_cells"][r_num],
                "finish_points": tb["scores"][r_num],
                "status": tb["statuses"][r_num],
                "gross_rank_before": r_before,
                "gross_rank_after": r_after,
                "gross_rank_delta": (r_before - r_after) if r_before is not None else None,
                "cum_gross_points_after": curr_totals[target_idx],
                "is_current_throwout": (tb["dropped_race_num"] == r_num),
            }
            for offset in (-2, -1, 1, 2):
                cand_idx = target_idx + offset
                if 0 <= cand_idx < len(boats):
                    rb = boats[cand_idx]
                    rb_before = prev_ranks.get(cand_idx)
                    rb_after = curr_ranks[cand_idx]
                    nearby_rival_race_results.append(
                        {
                            "boat_name": rb["boat_name"],
                            "official_pos": rb["official_pos"],
                            "relative_position": "ahead" if offset < 0 else "behind",
                            "race_finish": rb["raw_cells"][r_num],
                            "status": rb["statuses"][r_num],
                            "gross_rank_before": rb_before,
                            "gross_rank_after": rb_after,
                            "gross_rank_delta": (rb_before - rb_after) if rb_before is not None else None,
                            "is_current_throwout": (rb["dropped_race_num"] == r_num),
                        }
                    )

        is_today: bool | None = (
            (r_num in today_race_numbers) if today_race_numbers is not None else None
        )
        race_progression.append(
            {
                "race_number": r_num,
                "race_label": f"Race {r_num}",
                "is_today_race": is_today,
                "podium": podium,
                "notable_penalties": notable_penalties,
                "standings_after_gross": standings_after_gross,
                "notable_movers": notable_movers,
                "target_boat_race": target_boat_race,
                "nearby_rival_race_results": nearby_rival_race_results,
            }
        )
        prev_ranks = curr_ranks

    # Target boat day-level summary (entering vs exiting, throwout impact, gaps ahead/behind)
    target_boat_day_summary: dict[str, Any] | None = None
    if target_idx is not None:
        tb = boats[target_idx]
        ent_rank, ent_pts = entering_snapshot.get(target_idx, (None, None))
        day_r_nums = today_race_numbers if today_race_numbers is not None else completed_nums
        today_finishes = [
            {
                "race_label": f"Race {rn}",
                "finish_raw": tb["raw_cells"].get(rn, ""),
                "finish_points": tb["scores"].get(rn),
                "status": tb["statuses"].get(rn, ""),
                "is_current_throwout": (tb["dropped_race_num"] == rn),
            }
            for rn in day_r_nums
        ]

        boat_ahead: dict[str, Any] | None = None
        if target_idx > 0:
            ab = boats[target_idx - 1]
            gap = round(tb["net_total"] - ab["net_total"], 2)
            boat_ahead = {
                "pos": ab["official_pos"],
                "boat_name": ab["boat_name"],
                "sail_number": ab["sail_number"],
                "skipper": ab["skipper"],
                "net_points": ab["net_total"],
                "gap_points": gap,
                "tied": abs(gap) < 1e-6,
            }

        boat_behind: dict[str, Any] | None = None
        if target_idx < len(boats) - 1:
            bb = boats[target_idx + 1]
            gap = round(bb["net_total"] - tb["net_total"], 2)
            boat_behind = {
                "pos": bb["official_pos"],
                "boat_name": bb["boat_name"],
                "sail_number": bb["sail_number"],
                "skipper": bb["skipper"],
                "net_points": bb["net_total"],
                "gap_points": gap,
                "tied": abs(gap) < 1e-6,
            }

        target_boat_day_summary = {
            "boat_name": tb["boat_name"],
            "sail_number": tb["sail_number"],
            "skipper": tb["skipper"],
            "entering_rank_gross": ent_rank,
            "entering_points_gross": ent_pts,
            "today_race_numbers": today_race_numbers,
            "today_finishes": today_finishes,
            "current_pos": tb["official_pos"],
            "current_net_points": tb["net_total"],
            "current_gross_points": tb["gross_total"],
            "net_rank_delta_today": (ent_rank - tb["official_pos"]) if ent_rank is not None else None,
            "dropped_score": tb["dropped_score"],
            "dropped_race_label": tb["dropped_race_label"],
            "dropped_status": tb["dropped_status"],
            "throwout_burned": tb["throwout_burned"],
            "boat_ahead": boat_ahead,
            "boat_behind": boat_behind,
        }

    # Build deterministic competitor watchlist candidates for pre_day Strategic Considerations
    recent_r_nums = completed_nums[-2:] if len(completed_nums) >= 2 else completed_nums

    def _compact_boat(b: dict[str, Any]) -> dict[str, Any]:
        return {
            "pos": b["official_pos"],
            "boat_name": b["boat_name"],
            "sail_number": b["sail_number"],
            "skipper": b["skipper"],
            "net_points": b["net_total"],
            "race_finishes": {f"R {rn}": b["raw_cells"].get(rn, "") for rn in completed_nums},
            "recent_finishes": {f"R {rn}": b["raw_cells"].get(rn, "") for rn in recent_r_nums},
            "dropped_score": b["dropped_score"],
            "dropped_race_label": b["dropped_race_label"],
            "throwout_burned": b["throwout_burned"],
        }

    leaders = [_compact_boat(b) for b in boats[:3]]

    nearby_rivals: list[dict[str, Any]] = []
    if target_idx is not None:
        tb = boats[target_idx]
        for offset in (-2, -1, 1, 2):
            cand_idx = target_idx + offset
            if 0 <= cand_idx < len(boats):
                rb = boats[cand_idx]
                diff = round(abs(rb["net_total"] - tb["net_total"]), 2)
                entry = _compact_boat(rb)
                entry["relative_position"] = "ahead" if offset < 0 else "behind"
                entry["point_gap"] = diff
                entry["tied"] = abs(diff) < 1e-6
                nearby_rivals.append(entry)

    in_form_movers: list[dict[str, Any]] = []
    for b in boats[3:]:
        if b["row_index"] == target_idx:
            continue
        recent_pts = [b["scores"][rn] for rn in recent_r_nums if b["scores"].get(rn) is not None and not b["statuses"].get(rn)]
        if not recent_pts:
            continue
        if min(recent_pts) <= 5.0:
            entry = _compact_boat(b)
            entry["best_recent_finish"] = min(recent_pts)
            entry["avg_recent_finish"] = round(sum(recent_pts) / len(recent_pts), 2)
            in_form_movers.append(entry)
    in_form_movers.sort(key=lambda x: (x["avg_recent_finish"], x["best_recent_finish"], x["pos"]))
    in_form_movers = in_form_movers[:4]

    return {
        "completed_race_numbers": completed_nums,
        "today_race_numbers": today_race_numbers,
        "today_races_source": today_races_source,
        "throwout_active": any_throwout,
        "race_progression": race_progression,
        "target_boat_day_summary": target_boat_day_summary,
        "boats_to_watch_candidates": {
            "leaders": leaders,
            "nearby_rivals": nearby_rivals,
            "in_form_movers": in_form_movers,
        },
    }


def filter_results_for_briefing(
    results: ResultsExtractionResult,
    division_filter: str | None = None,
    boat_name: str | None = None,
    max_rows_per_division: int = 12,
    max_races: int | None = None,
    through_day: int | None = None,
    prior_races_completed_by_division: dict[str, int] | None = None,
    default_prior_races: int | None = None,
) -> dict:
    """Return a clean, compact, LLM-friendly summary dict of race results with deterministic race analytics."""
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
        nearby_rows = []
        if boat_name:
            b_needle = boat_name.strip().lower()
            matched_indices: list[int] = []
            for idx, row in enumerate(rows):
                if any(b_needle in val.lower() for val in row.values()):
                    highlighted_rows.append(row)
                    matched_indices.append(idx)
            if matched_indices:
                t_idx = matched_indices[0]
                lo = max(0, t_idx - 2)
                hi = min(len(rows), t_idx + 3)
                nearby_rows = [rows[i] for i in range(lo, hi) if i != t_idx]

        prior_completed = _match_prior_races_for_division(
            div.division,
            prior_races_completed_by_division,
            default_prior=default_prior_races,
        )
        analytics = compute_division_race_analytics(
            headers,
            rows,
            races_completed,
            boat_name=boat_name,
            prior_races_completed=prior_completed,
        )

        serialized_divisions.append(
            {
                "division": div.division,
                "boats_count": div.boats_count,
                "races_completed": races_completed,
                "sliced_to_max_races": max_races if was_sliced else None,
                "headers": headers,
                "top_standings": top_rows,
                "highlighted_boat_rows": highlighted_rows,
                "nearby_boat_rows": nearby_rows,
                "race_analytics": analytics,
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
