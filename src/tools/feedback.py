import re
from datetime import date
from pathlib import Path
from typing import Any

from src.models.briefing import BriefingPhase

FEEDBACK_EXTENSIONS = {".md", ".txt"}
DEFAULT_MAX_CHARS_PER_FILE = 12000
DEFAULT_MAX_TOTAL_CHARS = 40000

_DAY_FILENAME_RE = re.compile(r"(?:^|[^a-z0-9])day[\s_-]*(\d+)(?:[^a-z0-9]|$)", re.IGNORECASE)
_SHORT_DAY_FILENAME_RE = re.compile(r"^d(\d+)[_-]", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")

_MONTHS: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_MONTH_PATTERN = "|".join(sorted(_MONTHS.keys(), key=len, reverse=True))
_NATURAL_DATE_MDY_RE = re.compile(
    rf"\b({_MONTH_PATTERN})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,|\s)+\s*(\d{{4}})\b",
    re.IGNORECASE,
)
_NATURAL_DATE_DMY_RE = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_PATTERN})\.?(?:,|\s)+\s*(\d{{4}})\b",
    re.IGNORECASE,
)


def _normalize_alnum(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.strip().lower())


def _is_ignored_feedback_file(path: Path) -> bool:
    """Ignore dotfiles, underscore-prefixed files, templates, READMEs, and unsupported extensions."""
    if not path.is_file():
        return True
    name = path.name
    if name.startswith(".") or name.startswith("_"):
        return True
    if path.suffix.lower() not in FEEDBACK_EXTENSIONS:
        return True
    stem_lower = path.stem.lower()
    if "template" in stem_lower or stem_lower == "readme":
        return True
    return False


def _parse_date_string(raw: str) -> str | None:
    """Parse ISO or natural English date string into canonical YYYY-MM-DD."""
    cleaned = raw.strip()
    if not cleaned:
        return None

    iso_m = _ISO_DATE_RE.search(cleaned)
    if iso_m:
        try:
            d = date.fromisoformat(iso_m.group(1))
            return d.isoformat()
        except ValueError:
            pass

    mdy = _NATURAL_DATE_MDY_RE.search(cleaned)
    if mdy:
        month_num = _MONTHS.get(mdy.group(1).lower())
        day_num = int(mdy.group(2))
        year_num = int(mdy.group(3))
        if month_num:
            try:
                return date(year_num, month_num, day_num).isoformat()
            except ValueError:
                pass

    dmy = _NATURAL_DATE_DMY_RE.search(cleaned)
    if dmy:
        day_num = int(dmy.group(1))
        month_num = _MONTHS.get(dmy.group(2).lower())
        year_num = int(dmy.group(3))
        if month_num:
            try:
                return date(year_num, month_num, day_num).isoformat()
            except ValueError:
                pass

    return None


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse simple optional YAML frontmatter (`--- ... ---`) without external dependencies."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text

    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        key_norm = key.strip().lower()
        val_clean = val.strip()
        # Strip inline comment when unquoted
        if val_clean and val_clean[0] not in ('"', "'") and " #" in val_clean:
            val_clean = val_clean.split(" #", 1)[0].strip()
        if len(val_clean) >= 2 and val_clean[0] == val_clean[-1] and val_clean[0] in ('"', "'"):
            val_clean = val_clean[1:-1].strip()
        if key_norm and val_clean:
            meta[key_norm] = val_clean

    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return meta, body


def _extract_filename_metadata(stem: str) -> tuple[int | None, str | None, str]:
    """Extract (day_number, race_date, boat_name_guess) from a feedback filename stem."""
    day_num: int | None = None
    day_m = _DAY_FILENAME_RE.search(stem) or _SHORT_DAY_FILENAME_RE.search(stem)
    if day_m:
        day_num = int(day_m.group(1))

    race_date: str | None = None
    date_m = _ISO_DATE_RE.search(stem)
    if date_m:
        race_date = _parse_date_string(date_m.group(1))

    # Infer boat slug from the portion after 'feedback' or after day/date prefix
    boat_guess = ""
    fb_match = re.search(r"feedback[\s_-]+(.+)$", stem, re.IGNORECASE)
    if fb_match:
        boat_guess = fb_match.group(1)
    else:
        residual = stem
        residual = _ISO_DATE_RE.sub("", residual)
        residual = re.sub(r"day[\s_-]*\d+", "", residual, flags=re.IGNORECASE)
        residual = re.sub(r"^d\d+[_-]", "", residual, flags=re.IGNORECASE)
        residual = re.sub(r"\bfeedback\b", "", residual, flags=re.IGNORECASE)
        residual = re.sub(r"\bnotes?\b", "", residual, flags=re.IGNORECASE)
        boat_guess = residual

    boat_guess = re.sub(r"[\s_-]+", " ", boat_guess).strip()
    return day_num, race_date, boat_guess


def _extract_body_date(body: str, max_lines: int = 12) -> str | None:
    """Scan the top non-empty lines of free-form notes for a race date."""
    seen = 0
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parsed = _parse_date_string(stripped)
        if parsed:
            return parsed
        seen += 1
        if seen >= max_lines:
            break
    return None


def parse_feedback_file(
    path: Path,
    *,
    feedback_root: Path | None = None,
    inferred_boat_folder: str = "",
) -> dict[str, Any]:
    """Read a single competitor feedback file and return normalized metadata + raw body."""
    raw_text = path.read_text(encoding="utf-8", errors="replace")
    frontmatter, body = _parse_frontmatter(raw_text)
    fn_day, fn_date, fn_boat = _extract_filename_metadata(path.stem)

    day_number: int | None = None
    if "day" in frontmatter:
        day_digits = re.search(r"\d+", frontmatter["day"])
        if day_digits:
            day_number = int(day_digits.group(0))
    if day_number is None:
        day_number = fn_day

    race_date: str | None = None
    if "date" in frontmatter:
        race_date = _parse_date_string(frontmatter["date"])
    if race_date is None:
        race_date = fn_date
    if race_date is None:
        race_date = _extract_body_date(body)

    folder_boat = re.sub(r"[\s_-]+", " ", inferred_boat_folder).strip() if inferred_boat_folder else ""
    boat_name = (
        frontmatter.get("boat")
        or frontmatter.get("boat_name")
        or frontmatter.get("yacht")
        or fn_boat
        or folder_boat
        or "Unspecified Boat"
    ).strip()

    rel_name = (
        path.relative_to(feedback_root).as_posix()
        if feedback_root is not None
        else path.name
    )

    return {
        "filename": rel_name,
        "relative_path": f"../feedback/{rel_name}",
        "day_number": day_number,
        "race_date": race_date,
        "boat_name": boat_name,
        "sail_number": frontmatter.get("sail_number", ""),
        "boat_class": frontmatter.get("boat_class") or frontmatter.get("class") or frontmatter.get("division", ""),
        "author": frontmatter.get("author", ""),
        "content": body.strip(),
    }


def load_feedback_for_briefing(
    regatta_dir: Path,
    phase: BriefingPhase,
    day_number: int | None = None,
    target_date: str | None = None,
    boat_class: str | None = None,
    boat_name: str | None = None,
    max_chars_per_file: int = DEFAULT_MAX_CHARS_PER_FILE,
    max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
) -> dict[str, Any]:
    """Deterministically discover and causally filter competitor feedback for a regatta briefing.

    Causal policy:
      - `pre_regatta`: no feedback permitted.
      - `pre_day` (Day 1): no feedback permitted.
      - `pre_day` (Day N >= 2): ALL previous completed days (`1 <= day < N`, or `race_date < target_date`).
      - `end_of_day` (Day N): THIS race day (`day == N`, or `race_date == target_date`); never future days.
    """
    feedback_dir = regatta_dir / "feedback"
    scope = "previous_days" if phase == "pre_day" else "race_day"

    if phase == "pre_regatta":
        return {
            "available": False,
            "scope": scope,
            "feedback_excluded": True,
            "reason": "No competitor feedback is included in pre_regatta briefings.",
            "days_covered": [],
            "feedback_count": 0,
            "source_files": [],
            "entries": [],
            "warnings": [],
        }

    # Strict privacy policy: competitor feedback is per-boat private data and is NEVER loaded
    # or shared in generic (boat-agnostic) regatta briefings (pre_day or end_of_day).
    if not (boat_name or "").strip():
        return {
            "available": False,
            "scope": scope,
            "feedback_excluded": True,
            "reason": "Competitor feedback is strictly per-boat and excluded from generic regatta briefings.",
            "days_covered": [],
            "feedback_count": 0,
            "source_files": [],
            "entries": [],
            "warnings": [],
        }

    if phase == "pre_day" and day_number is not None and day_number <= 1:
        return {
            "available": False,
            "scope": scope,
            "feedback_excluded": True,
            "reason": "Day 1 pre_day has no previous completed race days.",
            "days_covered": [],
            "feedback_count": 0,
            "source_files": [],
            "entries": [],
            "warnings": [],
        }

    if not feedback_dir.exists() or not feedback_dir.is_dir():
        return {
            "available": False,
            "scope": scope,
            "days_covered": [],
            "feedback_count": 0,
            "source_files": [],
            "entries": [],
            "warnings": [],
        }

    norm_target_date = _parse_date_string(target_date) if target_date else None
    norm_class_filter = _normalize_alnum(boat_class) if boat_class else ""
    norm_boat_focus = _normalize_alnum(boat_name) if boat_name else ""

    candidate_files: list[tuple[Path, str]] = []
    for p in sorted(feedback_dir.iterdir()):
        if p.is_dir():
            if p.name.startswith(".") or p.name.startswith("_"):
                continue
            for sub in sorted(p.iterdir()):
                if not _is_ignored_feedback_file(sub):
                    candidate_files.append((sub, p.name))
        elif not _is_ignored_feedback_file(p):
            candidate_files.append((p, ""))

    matched: list[dict[str, Any]] = []
    warnings: list[str] = []

    for path, folder_boat in candidate_files:
        try:
            entry = parse_feedback_file(
                path,
                feedback_root=feedback_dir,
                inferred_boat_folder=folder_boat,
            )
        except Exception as exc:
            warnings.append(f"Failed to read feedback file '{path.name}': {exc}")
            continue

        if not entry["content"]:
            warnings.append(f"Feedback file '{path.name}' is empty and was skipped.")
            continue

        e_day: int | None = entry["day_number"]
        e_date: str | None = entry["race_date"]

        if e_day is None and e_date is None:
            warnings.append(
                f"Feedback file '{path.name}' could not be matched to a race day or date "
                "(add 'day:' / 'date:' frontmatter or name it 'day<N>-feedback-<boat>.md')."
            )
            continue

        # Optional class filtering only when the feedback file explicitly specifies a class
        if norm_class_filter and entry["boat_class"]:
            e_class_norm = _normalize_alnum(entry["boat_class"])
            if e_class_norm and norm_class_filter not in e_class_norm and e_class_norm not in norm_class_filter:
                continue

        # Strict boat-specific isolation: debrief notes belong to their boat and must never be
        # shared with or leaked into another boat's briefing. When stored inside a per-boat
        # subfolder (`feedback/<boat_slug>/`), folder ownership is authoritative.
        e_boat_norm = _normalize_alnum(entry["boat_name"])
        folder_boat_norm = _normalize_alnum(folder_boat) if folder_boat else ""
        if norm_boat_focus:
            if folder_boat_norm:
                boat_matches = folder_boat_norm == norm_boat_focus
            else:
                boat_matches = bool(e_boat_norm and e_boat_norm == norm_boat_focus)
            if not boat_matches:
                continue

        # Strict causal day/date matching
        include = False
        if phase == "end_of_day":
            # Reject strictly future feedback
            if day_number is not None and e_day is not None and e_day > day_number:
                continue
            if norm_target_date and e_date and e_date > norm_target_date:
                continue

            if day_number is not None and e_day is not None:
                include = e_day == day_number
            elif norm_target_date and e_date:
                include = e_date == norm_target_date
            elif day_number is None and norm_target_date is None:
                include = True
        elif phase == "pre_day":
            if day_number is not None and e_day is not None:
                include = 1 <= e_day < day_number
            elif norm_target_date and e_date:
                include = e_date < norm_target_date

        if not include:
            continue

        entry["is_focus_boat"] = bool(norm_boat_focus)
        matched.append(entry)

    # Sort chronologically by day_number, race_date, filename
    matched.sort(
        key=lambda e: (
            e["day_number"] if e["day_number"] is not None else 9999,
            e["race_date"] or "",
            e["filename"].lower(),
        )
    )

    # Enforce per-file and total character budgets
    bounded_entries: list[dict[str, Any]] = []
    used_chars = 0
    for entry in matched:
        content = entry["content"]
        truncated = False
        if len(content) > max_chars_per_file:
            content = content[:max_chars_per_file] + "\n\n...[truncated]..."
            truncated = True
        remaining = max_total_chars - used_chars
        if remaining <= 0:
            warnings.append(
                f"Feedback file '{entry['filename']}' was omitted because total feedback character budget ({max_total_chars}) was reached."
            )
            continue
        if len(content) > remaining:
            content = content[:remaining] + "\n\n...[truncated]..."
            truncated = True
        used_chars += len(content)

        bounded_entries.append(
            {
                **entry,
                "content": content,
                "truncated": truncated,
            }
        )

    days_covered = sorted({int(e["day_number"]) for e in bounded_entries if e["day_number"] is not None})
    source_files = [str(e["filename"]) for e in bounded_entries]

    return {
        "available": bool(bounded_entries),
        "scope": scope,
        "phase": phase,
        "target_day_number": day_number,
        "target_date": norm_target_date or target_date,
        "days_covered": days_covered,
        "feedback_count": len(bounded_entries),
        "source_files": source_files,
        "entries": bounded_entries,
        "warnings": warnings,
    }
