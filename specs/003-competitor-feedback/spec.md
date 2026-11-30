# Feature Spec 003: Competitor Feedback Integration for Post-Race & Pre-Race Briefings (`003-competitor-feedback`)

## 1. Goal
Enable free-form competitor debrief notes stored in `regattas/<slug>/feedback/` to be automatically discovered, causally matched to the appropriate race day(s), and synthesized into regatta briefings:

- **Post-Race (`end_of_day`, Day $N$):** Incorporate Day $N$'s competitor feedback into both the **Race Day Summary** (`executive_summary`) and a dedicated **Competitor Feedback & On-Water Debrief** section.
- **Pre-Race (`pre_day`, Day $N \ge 2$):** Incorporate **all previous completed days' feedback (`Days 1..N-1`)** into the pre-race briefing—synthesizing recurring venue, wind/current, and execution lessons into a dedicated **Prior-Day Competitor Feedback & Lessons Learned** section, folding key prior-day takeaways into **Previous Day Summary** (`previous_day_summary`) and today's **Racer Action Checklist**, and cross-referencing prior on-water notes against today's weather and NOAA tide/current outlook.
- **Pre-Regatta (`pre_regatta`) & Day 1 Pre-Race (`pre_day`, Day 1):** No completed racing yet; feedback is excluded (`competitor_feedback = None`).
- **Feedback Template:** Provide a reusable, low-friction Markdown template (`templates/feedback_template.md` and per-regatta `_feedback_template.md`) while maintaining 100% backward compatibility with existing free-form files (e.g., `day1-feedback-velvethammer.md`, `day2-feedback-velvethammer.md`).

---

## 2. Feedback Folder & Template Contract

### 2.1 Directory & Naming Convention
- **Folder:** `regattas/<slug>/feedback/`
- **Supported Extensions:** `.md`, `.txt` (non-recursive).
- **Recommended Filename Convention:** `day<N>-feedback-<boatname>.md` (e.g., `day3-feedback-velvethammer.md`), matching existing files. Also supports `day_03_feedback_<boat>.md`, `day-3-<boat>.md`, `2026-11-29-feedback-<boat>.md`, and plain `.txt` files.
- **Ignored Files (Never Ingested):**
  - Dotfiles (`.DS_Store`, `.gitkeep`, etc.)
  - Underscore-prefixed files (`_feedback_template.md`, `_draft.md`)
  - Files whose stem contains `template` or equals `readme` (case-insensitive)

### 2.2 Template (`templates/feedback_template.md`)
- Optional YAML frontmatter for exact metadata matching (`day`, `date`, `boat`, `sail_number`, `boat_class`, `author`).
- Lightweight free-form prompts covering Conditions Observed, per-race Crew/Start/Upwind/Downwind/Trim/Traffic notes, Key Takeaways, and Boat Prep/Tuning follow-ups.
- All frontmatter keys and sections are optional; raw free-form prose and bullets work identically.

---

## 3. Deterministic Tool Contract (`src/tools/feedback.py`)

```python
def load_feedback_for_briefing(
    regatta_dir: Path,
    phase: BriefingPhase,
    day_number: int | None = None,
    target_date: str | None = None,
    boat_class: str | None = None,
    boat_name: str | None = None,
    max_chars_per_file: int = 12000,
    max_total_chars: int = 40000,
) -> dict[str, Any]:
```

### 3.1 Metadata Extraction Priority
1. **Optional YAML Frontmatter** (`---` block at top of file): extracts `day` (int), `date` (`YYYY-MM-DD` or human date), `boat`, `sail_number`, `boat_class`, `author`.
2. **Filename Parsing:**
   - Day number: matches `day[\s_-]*(\d+)` or `^d(\d+)[_-]`.
   - ISO date: matches `(\d{4}-\d{2}-\d{2})`.
   - Boat name fallback: inferred from the trailing segment after `feedback[-_]` (or after day/date token) when not supplied in frontmatter.
3. **Top-of-File Date Fallback:** Scans the first 12 non-empty body lines for ISO (`YYYY-MM-DD`) or natural month-day-year dates (e.g., `Nov 15, 2026`, `November 22, 2026`).

### 3.2 Causal Filtering Rules (Aligned with `results_cutoff_day`)
- `pre_regatta` or (`pre_day` with `day_number <= 1`): returns `available=False`, `entries=[]`, `days_covered=[]`.
- `end_of_day` (Day $N$ / `target_date`):
  - `scope = "race_day"`
  - Includes entries matching `entry.day_number == day_number` OR (`entry.day_number is None` and `entry.race_date == target_date`) OR (`day_number is None` and `entry.race_date == target_date`).
  - Strictly excludes future days (`entry.day_number > day_number` or `entry.race_date > target_date`).
- `pre_day` (Day $N \ge 2$ / `target_date`):
  - `scope = "previous_days"`
  - Includes **all** entries with `1 <= entry.day_number < day_number`, OR (when `entry.day_number is None`) `entry.race_date < target_date`.
  - Strictly excludes `entry.day_number >= day_number` or `entry.race_date >= target_date`.
  - Sorted chronologically by `(day_number or 999, race_date or "", filename)`.
- **Class & Strict Per-Boat Isolation:**
  - If `boat_class` is configured and an entry explicitly declares a non-matching `boat_class` in frontmatter, exclude it; entries without explicit `boat_class` are retained.
  - **Strict boat isolation:** When `boat_name` is set for a briefing (e.g., `Velvet Hammer` or `Dragonfly`), **only** debrief files matching that exact normalized boat name (via frontmatter `boat:`, filename `day<N>-feedback-<boat>.md`, or subfolder `feedback/<boat_slug>/`) are loaded—debrief notes are boat-specific and are never shared with or leaked into another boat's briefing.
- **Warnings & Graceful Degradation:**
  - Missing or empty `feedback/` directory returns `available=False`, `feedback_count=0`, `entries=[]`, `warnings=[]`.
  - Non-template files in `feedback/` whose day and date cannot be determined emit an explicit warning and are excluded from causal matching rather than silently leaking wrong-day data.

---

## 4. Pydantic Data Models (`src/models/briefing.py`)

- `CompetitorFeedbackNote`:
  - `boat_name: str`
  - `day_number: int | None = None`
  - `race_date: str | None = None`
  - `source_file: str = ""`
  - `author: str = ""`
  - `crew_summary: str = ""`
  - `conditions_observed: str = ""`
  - `race_highlights: list[str]`
  - `key_takeaways: list[str]`
- `CompetitorFeedbackSection`:
  - `scope: Literal["race_day", "previous_days"] = "race_day"` *(deterministic)*
  - `days_covered: list[int] = []` *(deterministic)*
  - `target_date: str | None = None` *(deterministic)*
  - `submissions_count: int = 0` *(deterministic)*
  - `source_files: list[str] = []` *(deterministic)*
  - `summary: str = ""`
  - `observed_conditions: list[str] = []`
  - `tactical_and_execution_themes: list[str] = []`
  - `coaching_recommendations: list[str] = []`
  - `competitor_notes: list[CompetitorFeedbackNote] = []`
- `CompetitorFeedbackDraft`: Slim Stage 2 Structured Outputs schema omitting deterministic fields.
- `RegattaBriefing.competitor_feedback: CompetitorFeedbackSection | None = None`
- `RegattaBriefingSynthesis.competitor_feedback: CompetitorFeedbackDraft | None = None`

---

## 5. Gemini Agent & Renderer Integration

### 5.1 Agent (`src/agent/briefing_agent.py`)
- Expose `get_competitor_feedback` tool whenever `allow_results` is True (`end_of_day` and Day 2+ `pre_day`).
- Stage 1 prompt instructs calling `get_competitor_feedback`; deterministic safety net guarantees it executes if Stage 1 exits without calling it.
- Stage 2 synthesis rules:
  - **`end_of_day`:** Weave today's key competitor feedback into **Race Day Summary (`executive_summary`)** alongside standings/results; populate `competitor_feedback` reconciling day-local race numbering (e.g., "race 1" on Day 2) with cumulative series race numbers (e.g., Race 3) when results clarify the mapping; fold follow-ups into `action_items` / `next_day_preview`.
  - **`pre_day` (Day 2+):** Weave cumulative prior-day feedback takeaways into **Previous Day Summary (`previous_day_summary`)** (keeping `executive_summary` focused on TODAY's upcoming race day); populate `competitor_feedback` with cross-day venue/wind/current observations, execution themes, actionable `coaching_recommendations` tailored to today's forecast weather & tides, and chronological per-day/per-boat debrief notes; fold carry-forward items into today's `action_items`.
- Deterministically enforce `briefing.competitor_feedback = None` when `not allow_results` or no feedback files matched, and stamp `scope`, `days_covered`, `target_date`, `submissions_count`, `source_files`, and `sources_used` from Python tool outputs.

### 5.2 Rendering (`src/render/briefing_renderer.py`, `briefing.html.j2`, `src/morning_briefing.py`)
- **`end_of_day`:** Render **Competitor Feedback & On-Water Debrief** directly after **Standings & Race Results Recap** (before **Next-Day Preview**).
- **`pre_day` (Day 2+):** Render **Prior-Day Competitor Feedback & Lessons Learned** directly after **Previous Day Summary** (before **Course, Marks & Diagrams**).
- Include stat card in `.stats-grid`, per-boat/per-day debrief cards with `Day N` badges and links to `../feedback/<filename>`, and a `"Competitor Feedback"` row in CLI summary output.

---

## 6. Acceptance Criteria
- [ ] `templates/feedback_template.md` and `regattas/50577_20262027_AYC_Frostbite_Series_1/feedback/_feedback_template.md` exist with optional YAML frontmatter and free-form sailing debrief prompts.
- [ ] `src/tools/feedback.py` discovers `.md`/`.txt` feedback files, ignores templates/dotfiles/README, extracts metadata from frontmatter/filename/content date, and enforces strict causal filtering (`Day N` on `end_of_day`; `Days 1..N-1` on `pre_day` Day 2+; none on `pre_regatta` and `pre_day` Day 1).
- [ ] Existing free-form files (`day1-feedback-velvethammer.md`, `day2-feedback-velvethammer.md`) parse and match cleanly with zero edits.
- [ ] Pydantic models (`CompetitorFeedbackNote`, `CompetitorFeedbackSection`, `CompetitorFeedbackDraft`) are wired into `RegattaBriefing` and `RegattaBriefingSynthesis`.
- [ ] `MorningBriefingAgent` exposes `get_competitor_feedback` on `end_of_day` and Day 2+ `pre_day`, includes a deterministic safety net, integrates feedback into `executive_summary` (`end_of_day`) and `previous_day_summary` (`pre_day`), and stamps deterministic metadata/sources.
- [ ] Markdown, HTML, JSON, and CLI summary renderers display the Competitor Feedback section cleanly in phase-appropriate positions with links to source files.
- [ ] Offline `pytest` suite (`tests/test_competitor_feedback.py` + existing tests) passes completely.
- [ ] Live smoke tests for Day 2 `end_of_day` and Day 3 `pre_day` confirm real competitor feedback is incorporated into generated briefings.
