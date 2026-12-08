# Feature Spec 008: Coach's Written Race Plan, Process Goals & Post-Race Execution Review (`008-coach-race-plan-and-review`)

## 1. Goal

Upgrade the pre-race and post-race briefing loop so a crew receives a structured, coach-authored written race plan before leaving the dock and is measured directly against that plan at the end of the day:

1. **Pre-Race (`pre_day`) — Written Race Plan & Process Goals (inside `Strategic Considerations`):**
   - Replace generic unstructured `weather_strategy` bullets with an explicit, coach-authored race plan synthesizing weather forecast, NOAA tides/currents, course geometry, boat tuning, prior-day feedback, and rival tendencies:
     - **Process Goals (`process_goals`):** 3–5 controllable, execution-focused goals (e.g., *"Conquer the pin start with clean air and full pace at the gun"*, *"Keep active and lazy jib sheets separated on every tack — zero winch overrides"*) — explicitly avoiding finish-place outcomes (e.g., *"finish 3rd"*).
     - **Start Strategy (`start_strategy`):** 2–4 concrete pre-start and starting calls combining wind shift/bias, current set/drift, pre-start line sight/time-distance checks, lane protection, and rival positioning.
     - **Beat Plan (`beat_plan`):** 2–4 concrete upwind tactical calls combining favored side, persistent vs. oscillating shift response, pressure/current relief lanes, trim/mode transitions, and cover/leverage against key rivals.
     - **Run Plan (`run_plan`):** 2–4 concrete downwind tactical calls combining gybe timing on shifts vs. pressure lanes, puff/lull steering/trim modes, favorable current conveyor vs. chop, and leeward mark/gate approach and traffic avoidance.
     - **Boats to Watch on the Water (`boats_to_watch`):** Retained as-is.
   - Keep `weather_strategy` on the model for 100% backward compatibility with previously generated `.json` briefings.
2. **Post-Race (`end_of_day`) — Plan Execution Review (Measuring the Day Against the Plan):**
   - Deterministically load Day $N$'s saved `pre_day` briefing JSON (with strict per-boat isolation so one boat's private plan never leaks into another boat's recap).
   - Add a **Plan Execution Review** section that measures the day against the morning written plan:
     - **Overall Execution Summary (`overall_execution_summary`):** Concise synthesis of how closely the crew executed the morning's framework.
     - **Process Goals Scorecard (`process_goal_checks`):** Each morning process goal graded honestly as `achieved`, `partial`, `missed`, or `unobserved` (when crew debrief notes are absent or do not address that goal — never fabricating on-water events).
     - **Execution vs. Plan (`start_execution`, `beat_execution`, `run_execution`):** Concise coaching evaluation of starts, upwind beats, and downwind runs against the written plan.
     - **Carry-Forward Coaching Focus (`carry_forward_focus`):** 2–3 concrete process adjustments for the next race day.
   - When no Day $N$ `pre_day` briefing exists on disk, deterministically omit `plan_execution_review` (`None`) rather than inventing a pre-race plan.

---

## 2. Pydantic Schema Contract (`src/models/briefing.py`)

All new fields have safe defaults so previously generated `.json` briefings remain 100% valid. Stage 2 schema JSON (`RegattaBriefingSynthesis.model_json_schema()`) MUST remain under the 20,000-byte Gemini constrained-decoding serving guard.

### 2.1 Extended `StrategicConsiderations` & Stage 2 Draft
- `StrategicConsiderations(BaseModel)`:
  - `coach_overview: str = ""`
  - `start_strategy: list[str] = Field(default_factory=list)`
  - `beat_plan: list[str] = Field(default_factory=list)`
  - `run_plan: list[str] = Field(default_factory=list)`
  - `process_goals: list[str] = Field(default_factory=list)`
  - `weather_strategy: list[str] = Field(default_factory=list)` *(retained for legacy JSON compatibility)*
  - `boats_to_watch: list[BoatToWatch] = Field(default_factory=list)`
- `StrategicConsiderationsDraft(BaseModel)` *(slim Stage 2 schema omitting legacy `weather_strategy`)*

### 2.2 New Post-Race Execution Review Models
- `ProcessGoalCheck(BaseModel)`:
  - `goal: str`
  - `status: Literal["achieved", "partial", "missed", "unobserved"] = "unobserved"`
  - `assessment: str`
- `PlanExecutionReview(BaseModel)`:
  - `source_pre_day_file: str = ""` *(canonical pre-day JSON basename, stamped deterministically in Python)*
  - `overall_execution_summary: str = ""`
  - `start_execution: str = ""`
  - `beat_execution: str = ""`
  - `run_execution: str = ""`
  - `process_goal_checks: list[ProcessGoalCheck] = Field(default_factory=list)`
  - `carry_forward_focus: list[str] = Field(default_factory=list)`
- `PlanExecutionReviewDraft(BaseModel)` *(slim Stage 2 schema omitting `source_pre_day_file`)*
- `RegattaBriefing.plan_execution_review: PlanExecutionReview | None = None`
- `RegattaBriefingSynthesis.strategic_considerations: StrategicConsiderationsDraft | None = None`
- `RegattaBriefingSynthesis.plan_execution_review: PlanExecutionReviewDraft | None = None`

---

## 3. Deterministic Pre-Race Plan Loader Contract (`src/agent/briefing_agent.py`)

```python
def _load_same_day_pre_race_plan(
    regatta_dir: Path,
    day_number: int | None,
    target_date: str | None = None,
    boat_name: str | None = None,
) -> dict[str, Any]:
```

### 3.1 Lookup & Strict Per-Boat Isolation Rules
- **Boat-specific (`boat_name` set):**
  1. Search `regatta_dir / "briefings" / boat_folder_slug(boat_name)` first.
  2. Fall back to `regatta_dir / "briefings"` root **only** if the matched JSON file has `boat_name_focus` matching `boat_name` (normalized) or `None`.
  3. **Never** read sibling boat subfolders (strict per-boat privacy and plan isolation).
- **Boat-agnostic (`boat_name` is `None`):**
  1. Search `regatta_dir / "briefings"` root only, ignoring files tagged with a specific `boat_name_focus`.
- **Filename matching priority (within each searched directory):**
  1. `day_{day_number:02d}_{target_date}_pre_day.json` (when both known)
  2. `day_{day_number:02d}_*_pre_day.json` / `day_{day_number:02d}_pre_day.json`
  3. `*_{target_date}_pre_day.json`
- **Returned payload:**
  - When found (`phase == "pre_day"`) and `strategic_considerations` has content: `available=True`, `source_pre_day_file` (canonical pre-day JSON basename, e.g. `day_03_2026-11-29_pre_day.json`), `strategic_considerations` dict, `has_process_goals` bool, concise `weather_headline`, and `weather_wind_summary` (if present in the pre-day JSON).
  - When missing, empty, or both `day_number` and `target_date` are `None`: `available=False`, `source_pre_day_file=""`, `strategic_considerations=None`, `has_process_goals=False`.

---

## 4. Agent Tooling & Synthesis Rules (`src/agent/briefing_agent.py`)

- **New deterministic tool (`get_pre_race_plan`):**
  - Declared on `end_of_day` briefings only.
  - Backed by `_load_same_day_pre_race_plan(...)` with a deterministic Stage 1 safety net so it always executes once on `end_of_day` even if Stage 1 exits without calling it.
- **Stage 2 `pre_day` rules (`strategic_considerations`):**
  - Require `coach_overview`, `start_strategy` (2–4 bullets), `beat_plan` (2–4 bullets), `run_plan` (2–4 bullets), `process_goals` (3–5 controllable execution goals — explicitly prohibiting finish-place targets), and `boats_to_watch` (2–5 boats).
  - Synthesize weather forecast, NOAA tides/currents, course geometry, boat tuning, prior-day feedback, and competitor context into the Start / Beat / Run plans.
- **Stage 2 `end_of_day` rules (`plan_execution_review`):**
  - When `get_pre_race_plan` returned `available=True`: populate `overall_execution_summary`, `start_execution`, `beat_execution`, `run_execution`, one `ProcessGoalCheck` per morning process goal (or `[]` when reviewing a legacy Spec 007 pre-day JSON that had no `process_goals` — never fabricating morning goals), and `carry_forward_focus`.
  - **Honest grading guardrail:** Ground assessments strictly in `get_competitor_feedback` and `get_race_results`. When competitor debrief notes are absent or do not mention a goal/leg, mark the status `"unobserved"` (unless official race results directly contradict a score-observable goal such as OCS/DNF/DSQ) and provide a concrete crew debrief question rather than fabricating on-water events.
  - When `get_pre_race_plan` returned `available=False` (or on non-`end_of_day` phases): deterministically force `briefing.plan_execution_review = None`.
  - Deterministically stamp `briefing.plan_execution_review.source_pre_day_file` in Python and backfill any omitted morning process goals as `"unobserved"`.

---

## 5. Rendering, Dedicated Written Race Plan Page, Feedback Template & CLI

### 5.1 Pre-Race `Strategic Considerations` & Dedicated Written Race Plan Page (`briefing_renderer.py`, `briefing.html.j2`, `race_plan.html.j2`)
- **Markdown (`.md`):** Render full **Strategic Considerations** inline directly after **Boat Setup & Tuning** (`coach_overview`, **Process Goals**, **Written Race Plan** Start / Beat / Run sections, and **Boats to Watch**; legacy fallback renders `Weather & Tactical Strategy` cleanly when Start/Beat/Run are absent).
- **HTML `pre_day` Page 1 (`briefing.html.j2`):** Render directly after **Boat Setup & Tuning** and before **Previous Day Summary** using the hybrid Page 1 pattern:
  - For modern Written Race Plans: `coach_overview`, **Process Goals (How Today Will Be Measured)** accented highlight callout box, and a concise **Written Race Plan** summary launcher bar (`Start · Beat · Run · N Boats to Watch` + **`Open Written Race Plan →`** button), plus top nav and `.page-tabs` links.
  - Legacy fallback: if rendering an older Spec 007 JSON that has only `weather_strategy` / `boats_to_watch`, render `Weather & Tactical Strategy` and `Boats to Watch` inline cleanly.
- **Dedicated Written Race Plan Page (`<stem>_race_plan.html` via `race_plan.html.j2`):**
  - Standalone, print-friendly 1-page tactician's sheet generated for `pre_day` briefings containing a Written Race Plan, linked from `pre_day`, `end_of_day`, sibling detail pages, and regatta/boat `index.html` hubs.
  - Uses `?from=` dynamic back-link supporting return to either `pre_day` or `end_of_day`.
  - Contains compact conditions/rig/tide context strip, `coach_overview`, **Process Goals**, 3-box **Written Race Plan** grid (**Start Strategy**, **Beat Plan (Upwind)**, **Run Plan (Downwind)**), and **Boats to Watch on the Water** cards.

### 5.2 Post-Race `Plan Execution Review` (`briefing_renderer.py`, `briefing.html.j2`)
- Render inline on `end_of_day` directly after **Standings & Race Results Recap** and before **Competitor Feedback & On-Water Debrief** (in both Markdown and HTML).
- Layout contents:
  1. Header with safe link directly to Day $N$'s dedicated Written Race Plan page (`<pre_day_stem>_race_plan.html?from=<eod_stem>.html`, falling back to `<pre_day_stem>.html#strategic-considerations` for legacy pre-day HTMLs, or plain text label when the target file is absent from an isolated export), plus top nav & `.page-tabs` tab.
  2. `overall_execution_summary` paragraph.
  3. **Process Goals Scorecard** with color-coded status badges (`Achieved`, `Partial`, `Missed`, `Unobserved / Needs Debrief`).
  4. **Execution vs. Plan** 3-box grid: **Start Execution**, **Beat Execution**, and **Run Execution**.
  5. **Carry-Forward Coaching Focus** bullets.

### 5.3 Competitor Feedback Template (`templates/feedback_template.md`) & CLI (`src/morning_briefing.py`)
- Add an optional `### Process Goals Check` prompt under `## Key Takeaways & Lessons Learned` in `templates/feedback_template.md` (100% backward compatible with free-form notes).
- Update `_print_briefing_summary` in `src/morning_briefing.py`:
  - Show process goal & race-plan counts in `"Strategic Brief"` on `pre_day`.
  - Show `"Written Race Plan"` HTML path when generated.
  - Add `"Plan Review"` row on `end_of_day` when `plan_execution_review` is populated.

---

## 6. Acceptance Criteria

1. `RegattaBriefingSynthesis.model_json_schema()` stays strictly under `20,000` bytes (`test_stage2_response_schema_excludes_raw_telemetry_submodels` passes).
2. `pre_day` briefings populate and render `process_goals`, `start_strategy`, `beat_plan`, `run_plan`, and `boats_to_watch` in both Markdown and HTML, while legacy JSONs containing only `weather_strategy` continue to validate and render cleanly.
3. `_load_same_day_pre_race_plan` enforces strict per-boat isolation (loads own boat's Day $N$ `pre_day` JSON, never reads another boat's folder, and returns `available=False` when absent).
4. `end_of_day` briefings populate and render **Plan Execution Review** when Day $N$'s `pre_day` plan exists (with honest `unobserved` status when crew debrief notes are absent and deterministic `source_pre_day_file` linking), and deterministically omit `plan_execution_review` (`None`) when no Day $N$ pre-race plan exists or on non-`end_of_day` phases.
5. The full offline pytest suite passes with zero regressions.
