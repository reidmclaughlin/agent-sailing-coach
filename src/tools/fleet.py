import json
import re
from datetime import datetime
from pathlib import Path
from bs4 import BeautifulSoup

from src.models.briefing import (
    BoatEntry,
    FleetDivisionEntries,
    FleetEntriesResult,
    StartingSequenceEntry,
)
from src.tools.results import _normalize_class_key

YACHTSCORING_SCRATCH_URL = "https://www.yachtscoring.com/event_scratch_sheet/{event_id}"

_RANK_PREFIX_RE = re.compile(r"^\d+\.?$")
_UMBRELLA_ONE_DESIGN_KEYS = {"onedesign", "od", "allentries", "unassigned", "entries"}


def _class_key_matches(candidate: str, needle_norm: str) -> bool:
    """Return True if a boat type/class matches needle_norm without numeric prefix collisions (e.g. J/10 != J/105)."""
    cand_norm = _normalize_class_key(candidate)
    if not cand_norm or not needle_norm:
        return False
    if cand_norm == needle_norm:
        return True
    if cand_norm.startswith(needle_norm):
        next_ch = cand_norm[len(needle_norm)]
        if not (needle_norm[-1].isdigit() and next_ch.isdigit()):
            return True
    if len(cand_norm) >= 3 and needle_norm.startswith(cand_norm):
        next_ch = needle_norm[len(cand_norm)]
        if not (cand_norm[-1].isdigit() and next_ch.isdigit()):
            return True
    return False


def _is_umbrella_division(division_name: str) -> bool:
    key = _normalize_class_key(division_name)
    return key in _UMBRELLA_ONE_DESIGN_KEYS or "onedesign" in key


def _pick_preferred_division_label(current: str, candidate: str) -> str:
    """Choose a clean canonical display label when merging equivalent class keys (e.g. 'J/105' over 'J105')."""
    cand = candidate.strip()
    if not current:
        return cand
    if cand and "/" in cand and "/" not in current:
        return cand
    return current


def _merge_equivalent_divisions(divisions: list[FleetDivisionEntries]) -> list[FleetDivisionEntries]:
    """Merge divisions whose normalized class keys are identical (e.g., 'J/105', 'J 105', 'J105')."""
    merged_entries: dict[str, list[BoatEntry]] = {}
    merged_labels: dict[str, str] = {}
    for div in divisions:
        key = _normalize_class_key(div.division) or div.division.strip().lower()
        merged_labels[key] = _pick_preferred_division_label(merged_labels.get(key, ""), div.division)
        merged_entries.setdefault(key, []).extend(div.entries)
    return [
        FleetDivisionEntries(
            division=merged_labels[key],
            boats_count=len(entries),
            entries=entries,
        )
        for key, entries in merged_entries.items()
        if entries
    ]


def parse_yachtscoring_scratch_sheet_html(
    html: str,
    regatta_id: str,
    scratch_url: str,
) -> FleetEntriesResult:
    """Parse YachtScoring's scratch sheet (Initial Starting Sequence + Entered Boats per Division)."""
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.find_all("table")
    starting_sequence: list[StartingSequenceEntry] = []
    divisions: list[FleetDivisionEntries] = []
    warnings: list[str] = []

    if not tables:
        warnings.append(f"No scratch sheet tables found at {scratch_url}.")
        return FleetEntriesResult(
            regatta_id=regatta_id,
            provider="yachtscoring",
            scratch_sheet_url=scratch_url,
            extracted_at=datetime.now().astimezone().isoformat(),
            warnings=warnings,
        )

    for table in tables:
        # Skip outer layout/wrapper tables (e.g., RegattaNetwork nested presentation tables)
        if table.find("table") is not None:
            continue
        rows = table.find_all("tr")
        if not rows:
            continue
        first_row_text = " ".join(c.get_text(" ", strip=True) for c in rows[0].find_all(["th", "td"])).lower()

        # Starting sequence table
        if "starting sequence" in first_row_text:
            for row in rows[1:]:
                cells = [c.get_text(" ", strip=True) for c in row.find_all(["th", "td"])]
                if len(cells) >= 2 and cells[0].isdigit():
                    starting_sequence.append(
                        StartingSequenceEntry(
                            start_number=cells[0],
                            division=cells[1],
                            rating_system=cells[2] if len(cells) >= 3 else "",
                        )
                    )
            continue

        # Scratch sheet / registration entries table (YachtScoring, RegattaNetwork, or generic club HTML)
        headers = [c.get_text(" ", strip=True).lower() for c in rows[0].find_all(["th", "td"])]
        is_entries_table = (
            any(
                kw in first_row_text
                for kw in ("yacht name", "boat name", "sail number", "bow/sail", "sail#")
            )
            or (
                ("skipper" in first_row_text or "owner" in first_row_text)
                and any(kw in first_row_text for kw in ("class", "division", "fleet", "club", "sail", "hometown"))
            )
            or (
                any(h in ("boat", "yacht", "sail", "sail no", "sail no.") for h in headers)
                and any(kw in first_row_text for kw in ("class", "division", "fleet", "club", "skipper", "owner", "type"))
            )
        )
        if is_entries_table:
            col_map: dict[str, int] = {}
            for idx, h in enumerate(headers):
                if "sail" in h:
                    col_map["sail_number"] = idx
                elif "bow" in h:
                    col_map.setdefault("bow_number", idx)
                elif "yacht name" in h or "boat name" in h or h in ("boat", "yacht"):
                    col_map["boat_name"] = idx
                elif "owner" in h or "skipper" in h or "helm" in h:
                    col_map["owner_skipper"] = idx
                elif "club" in h:
                    col_map["yacht_club"] = idx
                elif "home" in h or "port" in h or "hometown" in h:
                    col_map["home_port"] = idx
                elif ("class" in h or "division" in h or "fleet" in h or h == "section") and "rating" not in h:
                    col_map["division"] = idx
                elif "type" in h or "make" in h or "model" in h:
                    col_map["boat_type"] = idx
                elif "length" in h or "loa" in h:
                    col_map["length"] = idx
                elif "rating" in h or "aph" in h or "phrf" in h:
                    col_map["rating"] = idx

            if not any(k in col_map for k in ("boat_name", "sail_number", "bow_number", "owner_skipper")):
                continue

            current_div: str | None = None
            div_entries: dict[str, list[BoatEntry]] = {}
            div_labels: dict[str, str] = {}
            header_col_count = len(headers)

            for row in rows[1:]:
                cells = [c.get_text(" ", strip=True) for c in row.find_all(["th", "td"])]
                if not cells or not any(cells):
                    continue

                # Skip racing area banners (1-cell rows starting with "Racing Area:")
                if len(cells) == 1 and len(cells) < header_col_count:
                    label = cells[0]
                    if label.lower().startswith("racing area:"):
                        continue
                    current_div = label
                    div_key = _normalize_class_key(label) or label.lower()
                    div_labels[div_key] = _pick_preferred_division_label(div_labels.get(div_key, ""), label)
                    div_entries.setdefault(div_key, [])
                    continue

                # Narrow division sub-header rows like ['J/105', 'Rating'] or ['ORC 1', 'APH']
                # Only treat as a sub-header when the row has strictly fewer cells than the table header
                # so compact 2- or 3-column flat entry tables are never misclassified as sub-headers.
                if len(cells) <= 3 and len(cells) < header_col_count and not _RANK_PREFIX_RE.match(cells[0]):
                    label = cells[0].strip()
                    if label and not label.lower().startswith("racing area:"):
                        current_div = label
                        div_key = _normalize_class_key(label) or label.lower()
                        div_labels[div_key] = _pick_preferred_division_label(div_labels.get(div_key, ""), label)
                        div_entries.setdefault(div_key, [])
                    continue

                def _get(field: str) -> str:
                    i = col_map.get(field)
                    return cells[i].strip() if (i is not None and i < len(cells)) else ""

                row_div = _get("division")
                effective_div = row_div or current_div or "All Entries"
                div_key = _normalize_class_key(effective_div) or effective_div.strip().lower()
                div_labels[div_key] = _pick_preferred_division_label(div_labels.get(div_key, ""), effective_div)
                div_entries.setdefault(div_key, [])

                boat_name = _get("boat_name")
                raw_sail = _get("sail_number") or _get("bow_number")
                sail_no = re.sub(r"\s+", " ", raw_sail.strip(" -\u00a0–—")).strip()
                skipper = _get("owner_skipper")
                if not (boat_name or sail_no or skipper):
                    continue

                div_entries[div_key].append(
                    BoatEntry(
                        sail_number=sail_no,
                        boat_name=boat_name,
                        owner_skipper=skipper,
                        yacht_club=_get("yacht_club"),
                        home_port=_get("home_port"),
                        boat_type=_get("boat_type") or row_div,
                        length=_get("length"),
                        rating=_get("rating"),
                    )
                )

            for div_key, entries in div_entries.items():
                if entries:
                    divisions.append(
                        FleetDivisionEntries(
                            division=div_labels[div_key],
                            boats_count=len(entries),
                            entries=entries,
                        )
                    )

    divisions = _merge_equivalent_divisions(divisions)
    if not divisions:
        warnings.append(f"No entered boat rows could be parsed from scratch sheet at {scratch_url}.")

    return FleetEntriesResult(
        regatta_id=regatta_id,
        provider="yachtscoring",
        scratch_sheet_url=scratch_url,
        extracted_at=datetime.now().astimezone().isoformat(),
        starting_sequence=starting_sequence,
        divisions=divisions,
        warnings=warnings,
    )


def fetch_yachtscoring_fleet_entries(
    regatta_id: str,
    regatta_dir: Path,
    refresh: bool = False,
) -> FleetEntriesResult:
    """Fetch or load cached YachtScoring Scratch Sheet (entry list + starting sequence)."""
    cache_path = regatta_dir / "fleet_entries.json"
    scratch_url = YACHTSCORING_SCRATCH_URL.format(event_id=regatta_id)

    if not refresh and cache_path.exists():
        try:
            cached = FleetEntriesResult.model_validate(
                json.loads(cache_path.read_text(encoding="utf-8"))
            )
            if cached.divisions:
                return cached
        except Exception:
            pass

    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(scratch_url, wait_until="domcontentloaded", timeout=30000)
            # Wait for React to populate actual boat entry rows (not just an empty skeleton table)
            try:
                page.wait_for_function(
                    "() => document.querySelectorAll('table tr').length >= 10",
                    timeout=18000,
                )
            except Exception:
                try:
                    page.wait_for_selector("table tr td", timeout=8000)
                except Exception:
                    pass
            page.wait_for_timeout(500)
            html = page.content()
            browser.close()

        result = parse_yachtscoring_scratch_sheet_html(html, regatta_id, scratch_url)
        if result.divisions:
            regatta_dir.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        return result
    except Exception as exc:
        return FleetEntriesResult(
            regatta_id=regatta_id,
            provider="yachtscoring",
            scratch_sheet_url=scratch_url,
            extracted_at=datetime.now().astimezone().isoformat(),
            warnings=[f"Failed to scrape YachtScoring scratch sheet ({scratch_url}): {exc}"],
        )


def filter_fleet_entries_for_briefing(
    fleet: FleetEntriesResult,
    division_filter: str | None = None,
    boat_name: str | None = None,
) -> dict:
    """Return a clean LLM-friendly dict of entered boats and starting sequence for the designated class."""
    divisions = fleet.divisions
    warnings = list(fleet.warnings)
    matched_seq = [s.model_dump() for s in fleet.starting_sequence]

    if division_filter:
        needle_raw = division_filter.strip().lower()
        needle_norm = _normalize_class_key(division_filter)
        matched = [
            d for d in divisions
            if needle_raw in d.division.lower() or needle_norm in _normalize_class_key(d.division)
        ]
        if not matched and needle_norm:
            # Allow a more specific class focus (e.g., "Viper 640") to match a shorter fleet label (e.g., "Viper")
            matched = [
                d for d in divisions
                if (div_norm := _normalize_class_key(d.division))
                and len(div_norm) >= 3
                and div_norm in needle_norm
            ]
        matched_parent_divs: list[str] = []
        if not matched and needle_norm:
            # Fallback for mixed-class umbrella divisions (e.g., "One Design" containing J/105, J/44, J/109)
            # where individual entries carry the class in boat_type before separate class starts are assigned.
            by_type_candidates: list[tuple[FleetDivisionEntries, list[BoatEntry]]] = []
            for d in divisions:
                type_entries = [
                    e for e in d.entries
                    if _class_key_matches(e.boat_type, needle_norm)
                ]
                if type_entries:
                    by_type_candidates.append((d, type_entries))

            if len(by_type_candidates) > 1:
                if boat_name:
                    b_needle = boat_name.strip().lower()
                    boat_div_hits = [
                        pair for pair in by_type_candidates
                        if any(
                            b_needle in e.boat_name.lower() or b_needle in e.owner_skipper.lower()
                            for e in pair[1]
                        )
                    ]
                    if boat_div_hits:
                        by_type_candidates = boat_div_hits
                if len(by_type_candidates) > 1:
                    od_hits = [
                        pair for pair in by_type_candidates
                        if _is_umbrella_division(pair[0].division)
                    ]
                    if od_hits:
                        by_type_candidates = od_hits

            if by_type_candidates:
                matched = []
                for parent_div, type_entries in by_type_candidates:
                    matched_parent_divs.append(parent_div.division)
                    matched.append(
                        FleetDivisionEntries(
                            division=f"{parent_div.division} — {division_filter.strip()}",
                            boats_count=len(type_entries),
                            entries=type_entries,
                        )
                    )

        if matched:
            divisions = _merge_equivalent_divisions(matched)
        else:
            divisions = []
            warnings.append(
                f"No scratch sheet division matched boat_class '{division_filter}'. "
                f"Available divisions: {', '.join(d.division for d in fleet.divisions) or 'none'}."
            )

        seq_hits = [
            s.model_dump()
            for s in fleet.starting_sequence
            if needle_raw in s.division.lower() or needle_norm in _normalize_class_key(s.division)
        ]
        if not seq_hits and matched_parent_divs:
            parent_keys = {_normalize_class_key(p) for p in matched_parent_divs}
            seq_hits = [
                s.model_dump()
                for s in fleet.starting_sequence
                if _normalize_class_key(s.division) in parent_keys
            ]
        if seq_hits:
            matched_seq = seq_hits

    highlighted_entries: list[dict] = []
    if boat_name:
        b_needle = boat_name.strip().lower()
        for div in divisions:
            for e in div.entries:
                if b_needle in e.boat_name.lower() or b_needle in e.owner_skipper.lower():
                    highlighted_entries.append({"division": div.division, **e.model_dump()})

    return {
        "regatta_id": fleet.regatta_id,
        "provider": fleet.provider,
        "scratch_sheet_url": fleet.scratch_sheet_url,
        "extracted_at": fleet.extracted_at,
        "division_filter": division_filter,
        "total_regatta_boats": sum(d.boats_count for d in fleet.divisions),
        "total_regatta_divisions": len(fleet.divisions),
        "starting_sequence_all": [s.model_dump() for s in fleet.starting_sequence],
        "starting_sequence_for_class": matched_seq,
        "divisions": [d.model_dump() for d in divisions],
        "highlighted_boat_entries": highlighted_entries,
        "warnings": warnings,
    }
